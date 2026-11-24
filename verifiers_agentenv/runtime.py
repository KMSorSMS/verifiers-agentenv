"""A Verifiers custom runtime for single-container SETA tasks on AgentENV."""

from __future__ import annotations

import asyncio
import ipaddress
import math
import os
from collections.abc import AsyncIterator
from contextlib import suppress
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

import e2b_connect
from e2b import AsyncSandbox, Sandbox
from e2b.connection_config import KEEPALIVE_PING_HEADER, KEEPALIVE_PING_INTERVAL_SEC
from e2b.envd.process import process_pb2
from e2b.envd.rpc import authentication_header
from pydantic import Field
from verifiers.v1.configs.runtime import NetworkPolicyConfig
from verifiers.v1.errors import SandboxError
from verifiers.v1.runtimes import (
    CustomRuntimeConfig,
    CustomRuntimeInfo,
    Runtime,
    RuntimeBackend,
)
from verifiers.v1.runtimes.base import RuntimeProcess
from verifiers.v1.utils.aio import run_shielded

from .templates import ensure_template


class AgentENVConfig(CustomRuntimeConfig, NetworkPolicyConfig):
    aenv: Path = Path("aenv")
    image: str | None = None
    cpu: float | None = Field(default=None, gt=0)
    memory: float | None = Field(default=None, gt=0)
    disk: float | None = Field(default=None, gt=0)
    gpu: str | None = None
    terminal_only: bool = False
    workdir: str | None = None
    api_url: str = "http://127.0.0.1:28300"
    sandbox_url: str | None = None
    ubuntu_image: str | None = None
    ubuntu_apt_mirror: str | None = None
    sandbox_timeout: int = Field(default=1800, gt=0)
    build_timeout: int = Field(default=1800, gt=0, le=86400)


async def _output(queue: asyncio.Queue) -> AsyncIterator[bytes]:
    while (item := await queue.get()) is not None:
        if isinstance(item, Exception):
            raise item
        yield item


class AgentENVProcess(RuntimeProcess):
    def __init__(self, commands, pid: int, events) -> None:
        self._commands = commands
        self._pid = pid
        self._events = events
        self._out = asyncio.Queue()
        self._err = asyncio.Queue()
        self.stdout = _output(self._out)
        self.stderr = _output(self._err)
        self._finished = asyncio.create_task(self._drain())

    async def _drain(self) -> int:
        try:
            async for message in self._events:
                event = message.event
                if event.HasField("data"):
                    if event.data.stdout:
                        self._out.put_nowait(event.data.stdout)
                    if event.data.stderr:
                        self._err.put_nowait(event.data.stderr)
                elif event.HasField("end"):
                    return event.end.exit_code
            raise SandboxError(
                f"AgentENV stream for PID {self._pid} closed before its exit status"
            )
        except Exception as exc:
            error = SandboxError(f"AgentENV PID {self._pid} stream failed: {exc}")
            self._out.put_nowait(error)
            self._err.put_nowait(error)
            raise error from exc
        finally:
            self._out.put_nowait(None)
            self._err.put_nowait(None)
            await self._events.aclose()

    async def write(self, data: bytes) -> None:
        await self._commands.send_stdin(self._pid, data)

    async def wait(self) -> int:
        return await asyncio.shield(self._finished)

    async def poll(self) -> int | None:
        return self._finished.result() if self._finished.done() else None

    async def terminate(self) -> None:
        if self._finished.done() and self._finished.exception() is None:
            return
        request = process_pb2.SendSignalRequest(
            process=process_pb2.ProcessSelector(pid=self._pid),
            signal=process_pb2.SIGNAL_SIGTERM,
        )
        try:
            await self._commands._rpc.asend_signal(request, request_timeout=10)
        except e2b_connect.ConnectException as exc:
            if exc.status != e2b_connect.Code.not_found:
                raise

    async def kill(self) -> None:
        if not self._finished.done() or self._finished.exception() is not None:
            await self._commands.kill(self._pid, request_timeout=10)


class AgentENVBackend(RuntimeBackend):
    config_class = AgentENVConfig
    is_local = False
    SUPPORTS_TASK_IMAGES = True
    SUPPORTS_USER_SWITCHING = True

    def __init__(self, config: AgentENVConfig, name: str | None = None) -> None:
        super().__init__(name)
        self.config = config
        if (
            config.workdir is not None
            and not PurePosixPath(config.workdir).is_absolute()
        ):
            raise ValueError("AgentENV workdir must be an absolute guest path")
        self.info = CustomRuntimeInfo(**self.config.model_dump(mode="json"))
        self._sandbox: AsyncSandbox | None = None

    async def start(self) -> None:
        if self._sandbox is not None or self.stopped:
            raise SandboxError("This AgentENV backend already started or stopped")
        if not self.config.image:
            raise ValueError(
                "This task needs an environment/Dockerfile or an OCI image"
            )
        if self.config.gpu and self.config.gpu != "0":
            raise ValueError("AgentENV warm VM templates do not support GPU requests")
        key = os.environ["E2B_API_KEY"]
        template = await ensure_template(
            source=self.config.image,
            cpu=self.config.cpu,
            memory=self.config.memory,
            terminal_only=self.config.terminal_only,
            api_url=self.config.api_url,
            api_key=key,
            aenv=self.config.aenv,
            timeout=self.config.build_timeout,
            ubuntu_image=self.config.ubuntu_image,
            ubuntu_apt_mirror=self.config.ubuntu_apt_mirror,
        )
        # Once AgentENV receives create, capture its sandbox ID even if the rollout
        # is cancelled. Verifiers' provision_backend finally block can then free it.
        if self.config.disk and template.disk_mb < math.ceil(1024 * self.config.disk):
            raise SandboxError(
                f"Template disk is {template.disk_mb} MiB; task requests {self.config.disk} GiB"
            )
        await run_shielded(self._create(template.id, key))

    async def _create(self, template: str, key: str) -> None:
        self._sandbox = await AsyncSandbox.create(
            template=template,
            api_key=key,
            api_url=self.config.api_url,
            sandbox_url=self.config.sandbox_url or self.config.api_url,
            timeout=self.config.sandbox_timeout,
            secure=True,
            request_timeout=30,
        )
        self.info.id = self._sandbox.sandbox_id
        if self.config.workdir is None:
            # envd inherits the final OCI WorkingDir, including multi-stage Dockerfiles.
            result = await self.sandbox.commands.run("pwd -P", user="root", timeout=10)
            cwd = result.stdout.removesuffix("\n")
            if not PurePosixPath(cwd).is_absolute():
                raise SandboxError(
                    f"AgentENV returned an invalid working directory: {cwd!r}"
                )
            self.config = self.config.model_copy(update={"workdir": cwd})
            self.info.workdir = cwd

    @property
    def sandbox(self) -> AsyncSandbox:
        if self._sandbox is None:
            raise SandboxError("AgentENV sandbox is not running")
        return self._sandbox

    async def prepare_execution(
        self, routes: list[str] | None, network: NetworkPolicyConfig | None = None
    ) -> None:
        if not self.network_restricted and (
            network is None or not network.network_restricted
        ):
            return
        policy = network or self.config
        allow = []
        deny = []
        if routes is not None and policy.network_restricted:
            if policy.allow == ["*"]:
                # AgentENV denyOut only accepts IPv4 networks.
                for entry in policy.block:
                    if ipaddress.ip_network(entry, strict=False).version != 4:
                        raise ValueError(f"Unsupported AgentENV block rule: {entry}")
                deny = policy.block
            else:
                allow = list(
                    dict.fromkeys(
                        [h for route in routes if (h := urlsplit(route).hostname)]
                        + policy.allow
                    )
                )
                if any(":" in rule or "://" in rule for rule in allow):
                    raise ValueError(
                        "AgentENV allows IPv4 networks and domains, not port or URL rules"
                    )
                deny = ["0.0.0.0/0"]
        await self.sandbox.update_network(
            {"allow_out": allow, "deny_out": deny},
            request_timeout=15,
        )

    async def exec(
        self, runtime: Runtime, argv: list[str], env: dict[str, str]
    ) -> RuntimeProcess:
        if not argv:
            raise ValueError("AgentENV exec needs a nonempty argument list")
        commands = self.sandbox.commands
        # e2b 2.28's public command handle decodes every chunk as UTF-8, replacing
        # binary data and multibyte characters split across chunks. Use its same
        # authenticated envd stream before that decoding, without a login shell.
        request = process_pb2.StartRequest(
            process=process_pb2.ProcessConfig(
                cmd="/bin/sh",
                args=["-c", 'exec "$@"', "sh", *argv],
                cwd=self.config.workdir,
                envs=runtime.process_env(env),
            ),
            stdin=True,
        )
        events = commands._rpc.astart(
            request,
            headers={
                **authentication_header(commands._envd_version, runtime.user or "root"),
                KEEPALIVE_PING_HEADER: str(KEEPALIVE_PING_INTERVAL_SEC),
            },
            timeout=0,
            request_timeout=commands._connection_config.get_request_timeout(),
        )
        try:
            first = await anext(events)
            if not first.event.HasField("start") or first.event.start.pid <= 0:
                raise SandboxError("AgentENV returned no process start event")
            return AgentENVProcess(commands, first.event.start.pid, events)
        except BaseException:
            with suppress(Exception):
                await events.aclose()
            raise

    def _path(self, path: str) -> PurePosixPath:
        return PurePosixPath(self.config.workdir) / path

    async def write(self, runtime: Runtime, path: str, data: bytes) -> None:
        target = self._path(path)
        user = runtime.user or "root"
        try:
            await self.sandbox.files.make_dir(str(target.parent), user=user)
            await self.sandbox.files.write(str(target), data, user=user)
        except Exception as exc:
            raise SandboxError(f"AgentENV write {path!r}: {exc}") from exc

    async def read(
        self, runtime: Runtime, path: str, max_bytes: int | None = None
    ) -> bytes:
        if max_bytes is not None:
            return await super().read(runtime, path, max_bytes)
        try:
            return bytes(
                await self.sandbox.files.read(
                    str(self._path(path)),
                    format="bytes",
                    user=runtime.user or "root",
                )
            )
        except Exception as exc:
            raise SandboxError(f"AgentENV read {path!r}: {exc}") from exc

    async def teardown(self) -> None:
        if self._sandbox is not None:
            await self._sandbox.kill(request_timeout=10)
            self._sandbox = None

    def cleanup(self) -> None:
        if self._sandbox is not None:
            Sandbox.kill(
                self._sandbox.sandbox_id,
                api_key=os.environ["E2B_API_KEY"],
                api_url=self.config.api_url,
                request_timeout=10,
            )
            self._sandbox = None
