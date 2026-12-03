"""A Verifiers runtime for AgentENV task sandboxes."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import math
import os
import time
from collections.abc import AsyncIterator
from contextlib import suppress
from pathlib import Path, PurePosixPath
from typing import Annotated
from urllib.parse import urlsplit

import e2b_connect
from e2b import AsyncSandbox, Sandbox, SandboxNotFoundException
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

from .templates import APT_MIRROR_SCRIPT, BuildError, ensure_template

logger = logging.getLogger(__name__)

PROBE_TIMEOUT_S = 15.0
MAX_UNREACHABLE_PROBES = 3
LEASE_RETRY_BASE_S = 15.0
LEASE_RETRY_MAX_S = 60.0
LEASE_MIN_INTERVAL_S = 1.0
# Some images wipe /tmp mid-run (seen on ask_ubuntu__317), which deletes the
# uv script between writing it and running it.
SCRIPTS_DIR = "/var/tmp/vf-scripts"


class AgentENVConfig(CustomRuntimeConfig, NetworkPolicyConfig):
    aenv: Path = Path("aenv")
    compose_base_image: str | None = None
    image: str | None = None
    cpu: float | None = Field(default=None, gt=0)
    memory: float | None = Field(default=None, gt=0)
    disk: float | None = Field(default=None, gt=0)
    gpu: str | None = None
    terminal_only: bool = False
    workdir: str | None = None
    api_url: str = "http://127.0.0.1:28300"
    sandbox_url: str | None = None
    env: dict[
        Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")],
        Annotated[str, Field(pattern=r"^[^\x00]*$")],
    ] = Field(default_factory=dict)
    """Shared build and sandbox environment variables."""
    ubuntu_image: str | None = None
    ubuntu_apt_mirror: str | None = None
    sandbox_timeout: int = Field(default=1800, gt=0)
    max_sandbox_lifetime: float = Field(default=7200, gt=0)
    """Hard cap in seconds on total sandbox lifetime across lease renewals."""
    lease_warn_interval: float | None = Field(default=1800, gt=0)
    """Emit a warning every N seconds while a sandbox stays alive (None disables)."""
    stream_idle_timeout: float = Field(default=150, gt=0)
    """Seconds without any stream frame (keepalive included) before probing."""
    build_timeout: int = Field(default=1800, gt=0, le=86400)

    @property
    def initial_sandbox_timeout(self) -> int:
        return min(
            self.sandbox_timeout, max(1, math.ceil(self.max_sandbox_lifetime))
        )


async def _output(queue: asyncio.Queue) -> AsyncIterator[bytes]:
    while (item := await queue.get()) is not None:
        if isinstance(item, Exception):
            raise item
        yield item


class AgentENVProcess(RuntimeProcess):
    def __init__(
        self,
        sandbox: AsyncSandbox,
        commands,
        pid: int,
        events,
        idle_timeout: float,
    ) -> None:
        self._sandbox = sandbox
        self._commands = commands
        self._pid = pid
        self._events = events
        self._idle_timeout = idle_timeout
        self._out: asyncio.Queue = asyncio.Queue()
        self._err: asyncio.Queue = asyncio.Queue()
        self.stdout = _output(self._out)
        self.stderr = _output(self._err)
        self._finished = asyncio.create_task(self._drain())

    async def _probe(self) -> str:
        """Classify the sandbox behind this stream as "alive", "dead" or "unknown".

        `sandbox.is_running()` cannot be used here: it asks the AgentENV gateway's
        own `/health` route, so it answers True even after the sandbox is gone.
        """
        try:
            info = await asyncio.wait_for(
                self._sandbox.get_info(request_timeout=PROBE_TIMEOUT_S),
                timeout=PROBE_TIMEOUT_S + 5,
            )
        except SandboxNotFoundException:
            return "dead"
        except Exception:
            return "unknown"
        state = getattr(info, "state", "running")
        if getattr(state, "value", state) != "running":
            return "dead"
        try:
            processes = await asyncio.wait_for(
                self._sandbox.commands.list(request_timeout=PROBE_TIMEOUT_S),
                timeout=PROBE_TIMEOUT_S + 5,
            )
        except Exception as exc:
            # The control plane says "running", but envd inside the VM did not
            # respond (e.g. guest broke eth0/networking or froze). Treat as
            # unreachable so transient blips survive while persistent loss fails
            # after MAX_UNREACHABLE_PROBES instead of hanging forever.
            logger.warning(
                "AgentENV sandbox %s envd probe failed for PID %s (%s: %s); "
                "marking unreachable",
                getattr(self._sandbox, "sandbox_id", "<unknown>"),
                self._pid,
                type(exc).__name__,
                exc,
            )
            return "unknown"
        if all(getattr(process, "pid", None) != self._pid for process in processes):
            return "dead"
        return "alive"

    async def _drain(self) -> int:
        # A live envd sends `keepalive` every Keepalive-Ping-Interval even when the
        # command prints nothing. A reaped VM stops sending anything and never
        # closes the stream, and `timeout=0` leaves no read timeout to break the
        # wait, so without this watchdog a dead sandbox is awaited forever.
        pending: asyncio.Task = asyncio.ensure_future(anext(self._events))
        unreachable = 0
        try:
            while True:
                done, _ = await asyncio.wait({pending}, timeout=self._idle_timeout)
                if not done:
                    verdict = await self._probe()
                    if verdict == "dead":
                        raise SandboxError(
                            f"AgentENV sandbox died while PID {self._pid} was running"
                        )
                    if verdict == "unknown":
                        unreachable += 1
                        if unreachable >= MAX_UNREACHABLE_PROBES:
                            raise SandboxError(
                                f"AgentENV sandbox unreachable while PID {self._pid} was running"
                            )
                    else:
                        unreachable = 0
                    # Wait on the same pending `anext`: cancelling it would close
                    # the async generator and drop every later frame.
                    continue
                unreachable = 0
                try:
                    message = pending.result()
                except StopAsyncIteration:
                    raise SandboxError(
                        f"AgentENV stream for PID {self._pid} closed before its exit status"
                    ) from None
                event = message.event
                if event.HasField("data"):
                    if event.data.stdout:
                        self._out.put_nowait(event.data.stdout)
                    if event.data.stderr:
                        self._err.put_nowait(event.data.stderr)
                elif event.HasField("end"):
                    return event.end.exit_code
                pending = asyncio.ensure_future(anext(self._events))
        except Exception as exc:
            error = (
                exc
                if isinstance(exc, SandboxError)
                else SandboxError(f"AgentENV PID {self._pid} stream failed: {exc}")
            )
            self._out.put_nowait(error)
            self._err.put_nowait(error)
            raise error from (None if error is exc else exc)
        finally:
            if not pending.done():
                pending.cancel()
            # A pending `anext` keeps the generator "running"; cancelling it and
            # awaiting it here is what lets `aclose()` succeed.
            with suppress(BaseException):
                await pending
            self._out.put_nowait(None)
            self._err.put_nowait(None)
            with suppress(Exception):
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
    scripts_dir = SCRIPTS_DIR
    is_local = False
    SUPPORTS_TASK_IMAGES = True
    SUPPORTS_COMPOSE = True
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
        self._lease: asyncio.Task | None = None

    def deploy(self, **kwargs):
        from .deployment import AgentENVDeployment

        return AgentENVDeployment(self, **kwargs)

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
        try:
            template = await ensure_template(
                source=self.config.image,
                cpu=self.config.cpu,
                memory=self.config.memory,
                terminal_only=self.config.terminal_only,
                api_url=self.config.api_url,
                api_key=key,
                aenv=self.config.aenv,
                timeout=self.config.build_timeout,
                env=self.config.env,
                ubuntu_image=self.config.ubuntu_image,
                ubuntu_apt_mirror=self.config.ubuntu_apt_mirror,
            )
        except BuildError as exc:
            # Verifiers records type(exc).__name__, so emit exact SandboxError at the boundary.
            raise SandboxError(str(exc)) from exc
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
            envs=self.config.env,
            api_key=key,
            api_url=self.config.api_url,
            sandbox_url=self.config.sandbox_url or self.config.api_url,
            timeout=self.config.initial_sandbox_timeout,
            secure=True,
            request_timeout=30,
        )
        self.info.id = self._sandbox.sandbox_id
        if self.config.env.get("APT_MIRROR_ROOT"):
            # Pulled images and COPY-only stages have no shell RUN during build.
            await self.sandbox.commands.run(APT_MIRROR_SCRIPT, user="root", timeout=30)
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
        # Keep the lease ahead of the hard deadline while this episode runs.
        self._start_lease()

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
            return AgentENVProcess(
                self.sandbox,
                commands,
                first.event.start.pid,
                events,
                self.config.stream_idle_timeout,
            )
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

    async def _renew_lease(self) -> None:
        """Push the sandbox deadline forward while this episode runs, up to max_sandbox_lifetime.

        The lease is a hard deadline, so one transient failure must not end
        renewal: the episode would then be reaped mid-run. Total lifetime is
        still capped by ``max_sandbox_lifetime`` so a stuck sandbox cannot renew
        forever, and long-running sandboxes emit a warning every
        ``lease_warn_interval`` seconds.
        """
        started_at = time.monotonic()
        max_lifetime = self.config.max_sandbox_lifetime
        deadline = started_at + max_lifetime
        warn_interval = self.config.lease_warn_interval
        next_warn = started_at + warn_interval if warn_interval is not None else None

        interval = max(LEASE_MIN_INTERVAL_S, self.config.sandbox_timeout / 3)
        next_renew = started_at + interval
        backoff = LEASE_RETRY_BASE_S
        sandbox_id = (
            getattr(self._sandbox, "sandbox_id", None) or self.info.id or "<unknown>"
        )

        while True:
            now = time.monotonic()
            if now >= deadline:
                logger.warning(
                    "AgentENV sandbox %s reached max_sandbox_lifetime (%.0fs); "
                    "stopping lease renewal",
                    sandbox_id,
                    max_lifetime,
                )
                return

            next_wakeup = min(next_renew, deadline)
            if next_warn is not None:
                next_wakeup = min(next_wakeup, next_warn)
            sleep_for = max(0.0, next_wakeup - now)
            if sleep_for > 0:
                await asyncio.sleep(sleep_for)

            now = time.monotonic()
            if next_warn is not None and now >= next_warn and now < deadline:
                elapsed = now - started_at
                logger.warning(
                    "AgentENV sandbox %s has been running for %.1f min "
                    "(max_sandbox_lifetime=%.1f min)",
                    sandbox_id,
                    elapsed / 60.0,
                    max_lifetime / 60.0,
                )
                while next_warn <= now:
                    next_warn += warn_interval

            if now >= deadline:
                logger.warning(
                    "AgentENV sandbox %s reached max_sandbox_lifetime (%.0fs); "
                    "stopping lease renewal",
                    sandbox_id,
                    max_lifetime,
                )
                return

            if now < next_renew:
                continue

            remaining = deadline - now
            renew_timeout = min(
                self.config.sandbox_timeout, max(1, math.ceil(remaining))
            )
            try:
                await self.sandbox.set_timeout(
                    renew_timeout, request_timeout=PROBE_TIMEOUT_S
                )
            except asyncio.CancelledError:
                raise
            except SandboxNotFoundException:
                return
            except Exception:
                logger.warning(
                    "AgentENV lease renewal failed for sandbox %s; retrying in %.0fs",
                    sandbox_id,
                    backoff,
                    exc_info=True,
                )
                next_renew = time.monotonic() + backoff
                backoff = min(backoff * 2, LEASE_RETRY_MAX_S)
            else:
                next_renew = time.monotonic() + interval
                backoff = LEASE_RETRY_BASE_S

    def _start_lease(self) -> None:
        self._lease = asyncio.create_task(self._renew_lease())

    def _cancel_lease(self) -> None:
        if self._lease is not None:
            self._lease.cancel()
            self._lease = None

    async def _stop_lease(self) -> None:
        lease, self._lease = self._lease, None
        if lease is not None:
            lease.cancel()
            with suppress(BaseException):
                await lease

    async def teardown(self) -> None:
        await self._stop_lease()
        if self._sandbox is not None:
            await self._sandbox.kill(request_timeout=10)
            self._sandbox = None

    def cleanup(self) -> None:
        self._cancel_lease()
        if self._sandbox is not None:
            Sandbox.kill(
                self._sandbox.sandbox_id,
                api_key=os.environ["E2B_API_KEY"],
                api_url=self.config.api_url,
                request_timeout=10,
            )
            self._sandbox = None
