"""Verifiers runtime views of Docker services inside one AgentENV Compose guest."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import suppress
from typing import TYPE_CHECKING

from verifiers.v1.configs.runtime import NetworkPolicyConfig
from verifiers.v1.errors import SandboxError
from verifiers.v1.runtimes import CustomRuntimeInfo, Runtime, RuntimeBackend
from verifiers.v1.runtimes.base import RuntimeProcess
from verifiers.v1.utils.aio import run_shielded

from .runtime import SCRIPTS_DIR

if TYPE_CHECKING:
    from .runtime import AgentENVBackend


# The CLI and Unix socket are both inside the Compose guest. Its inherited
# DOCKER_HOST must never redirect control commands to another engine.
_DOCKER = ("/usr/local/bin/docker", "--host=unix:///var/run/docker.sock")


async def discover_services(
    guest: AgentENVBackend, *, workspace: str = "main", workdir: str | None = None
) -> dict[str, ComposeServiceBackend]:
    """Look up the actual service containers in the VM created by aenv compose up."""
    control = guest.bind(env={})
    containers = await control.run(
        [
            *_DOCKER,
            "ps",
            "--all",
            "--quiet",
            "--no-trunc",
            "--filter",
            "label=com.docker.compose.project=aenv",
        ],
        {},
    )
    if containers.exit_code or not containers.stdout.strip():
        raise SandboxError(
            f"Cannot find AgentENV Compose containers: {containers.stderr}"
        )

    # Request only the fields we need; inspect's full JSON includes service secrets.
    fields = (
        '[{{json .Id}},{{json (index .Config.Labels "com.docker.compose.service")}},'
        "{{json .Config.WorkingDir}},{{json .Config.Image}}]"
    )
    inspected = await control.run(
        [
            *_DOCKER,
            "inspect",
            "--type",
            "container",
            "--format",
            fields,
            *containers.stdout.split(),
        ],
        {},
    )
    if inspected.exit_code:
        raise SandboxError(
            f"Cannot inspect AgentENV Compose containers: {inspected.stderr}"
        )
    services = {}
    for line in inspected.stdout.splitlines():
        container, name, image_workdir, image = json.loads(line)
        if not name or name in services:
            raise SandboxError(f"Cannot bind a unique Compose service named {name!r}")
        service_workdir = (
            workdir if name == workspace and workdir is not None else image_workdir
        )
        services[name] = ComposeServiceBackend(
            guest, name, container, service_workdir or "/", image
        )
    return services


# docker exec keeps stdin/stdout attached but killing the CLI does not kill its target.
# The inner shell reports its PID before exec. setsid additionally gives the command
# its own process group on images with util-linux; keep a PID-only path for BusyBox.
_START = """
if setsid -w true >/dev/null 2>&1; then
    exec setsid -w sh -c 'printf "%s\\n" "-$$"; exec "$@"' vf-process "$@"
fi
printf '%s\\n' "$$"
exec "$@"
"""


async def _replay(prefix: bytes, stream: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    if prefix:
        yield prefix
    async for chunk in stream:
        yield chunk


class _ServiceProcess(RuntimeProcess):
    def __init__(
        self,
        process: RuntimeProcess,
        control: Runtime,
        signal_command: list[str],
        stdout: AsyncIterator[bytes],
    ) -> None:
        self._process = process
        self._control = control
        self._signal_command = signal_command
        self.stdout = stdout
        self.stderr = process.stderr

    async def write(self, data: bytes) -> None:
        await self._process.write(data)

    async def wait(self) -> int:
        return await self._process.wait()

    async def poll(self) -> int | None:
        return await self._process.poll()

    async def _signal(self, sig: str) -> None:
        if await self.poll() is None:
            result = await self._control.run([*self._signal_command, sig], {})
            if result.exit_code and await self.poll() is None:
                raise SandboxError(f"Compose process signal failed: {result.stderr}")

    async def terminate(self) -> None:
        await self._signal("TERM")

    async def kill(self) -> None:
        await self._signal("KILL")


class ComposeServiceBackend(RuntimeBackend):
    scripts_dir = SCRIPTS_DIR
    SUPPORTS_TASK_IMAGES = True
    SUPPORTS_USER_SWITCHING = True

    def __init__(
        self,
        guest: AgentENVBackend,
        name: str,
        container: str,
        workdir: str,
        image: str,
    ) -> None:
        super().__init__(name)
        self._guest = guest
        self._control = guest.bind(env={})
        self._container = container
        self.config = guest.config.model_copy(
            update={"workdir": workdir, "image": image}
        )
        self.info = CustomRuntimeInfo(
            **self.config.model_dump(mode="json"),
            id=f"{guest.info.id}/{name}",
            borrowed=True,
        )

    async def start(self) -> None:
        # The project owns the already-provisioned container and its lifetime.
        pass

    async def stop_container(self) -> None:
        """Stop this service for isolated grading while retaining its siblings and VM."""
        result = await self._control.run([*_DOCKER, "stop", self._container], {})
        if result.exit_code:
            raise SandboxError(
                f"Could not stop Compose service {self.name}: {result.stderr}"
            )

    async def prepare_execution(
        self, routes: list[str] | None, network: NetworkPolicyConfig | None = None
    ) -> None:
        await self._guest.prepare_execution(routes, network)

    def _argv(
        self, runtime: Runtime, env: dict[str, str], *, interactive: bool = False
    ) -> list[str]:
        args = [*_DOCKER, "exec"]
        if interactive:
            args.append("-i")
        if runtime.user is not None:
            args.extend(["--user", runtime.user])
        for key, value in runtime.process_env(env).items():
            args.extend(["--env", f"{key}={value}"])
        args.extend(["--workdir", self.config.workdir, self._container])
        return args

    async def exec(
        self, runtime: Runtime, argv: list[str], env: dict[str, str]
    ) -> RuntimeProcess:
        if not argv:
            raise ValueError("Compose exec needs a nonempty argument list")
        # Finish the short PID handshake on cancellation so we can signal the inner
        # process even if the caller was cancelled as docker exec was starting it.
        opening = asyncio.create_task(self._open(runtime, argv, env))
        try:
            return await asyncio.shield(opening)
        except asyncio.CancelledError:

            async def abort() -> None:
                process = await opening
                await process.kill()
                await process.wait()

            with suppress(Exception):
                await run_shielded(abort())
            raise

    async def _open(
        self, runtime: Runtime, argv: list[str], env: dict[str, str]
    ) -> RuntimeProcess:
        process = await self._control.exec(
            [
                *self._argv(runtime, env, interactive=True),
                "sh",
                "-c",
                _START,
                "vf-process",
                *argv,
            ],
            {},
        )
        header = bytearray()
        try:
            async with asyncio.timeout(30):
                async for chunk in process.stdout:
                    part, newline, rest = chunk.partition(b"\n")
                    header.extend(part)
                    if len(header) > 16:
                        raise SandboxError(
                            f"Invalid process ID from Compose service {self.name}"
                        )
                    if newline:
                        digits = header.removeprefix(b"-")
                        if not digits.isdigit() or int(digits) <= 1:
                            raise SandboxError(
                                f"Invalid process ID from Compose service {self.name}"
                            )
                        signal = [
                            *self._argv(runtime, {}),
                            "sh",
                            "-c",
                            'kill -"$2" "$1" 2>/dev/null || ! kill -0 "$1" 2>/dev/null',
                            "vf-signal",
                            header.decode("ascii"),
                        ]
                        return _ServiceProcess(
                            process,
                            self._control,
                            signal,
                            _replay(rest, process.stdout),
                        )
                error = b"".join([chunk async for chunk in process.stderr])
            raise SandboxError(
                f"Compose service {self.name} did not start the process: "
                f"{error.decode(errors='replace').strip()}"
            )
        except BaseException:
            with suppress(Exception):
                await run_shielded(process.kill())
            raise

    async def write(self, runtime: Runtime, path: str, data: bytes) -> None:
        # RuntimeProcess exposes writes but no half-close. The byte count lets head
        # finish even when the remote stdin stream stays open.
        command = [
            "sh",
            "-c",
            'mkdir -p -- "$(dirname -- "$1")" && head -c "$2" > "$1"',
            "vf-write",
            path,
            str(len(data)),
        ]
        process = await self.exec(runtime, command, {})
        try:
            for offset in range(0, len(data), 256 * 1024):
                await process.write(data[offset : offset + 256 * 1024])
            error = b"".join([chunk async for chunk in process.stderr])
            if await process.wait():
                raise SandboxError(
                    f"Compose write {path!r}: {error.decode(errors='replace')}"
                )
        except BaseException:
            with suppress(Exception):
                await run_shielded(process.kill())
            raise
