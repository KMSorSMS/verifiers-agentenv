"""Own one AgentENV Compose guest per solver or isolated grading attempt."""

from __future__ import annotations

import logging
import os
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from urllib.parse import unquote, urlsplit

from e2b import AsyncSandbox, Sandbox
from verifiers.v1.errors import SandboxError
from verifiers.v1.runtimes.compose import ComposeSpec
from verifiers.v1.runtimes.deployment import Deployment
from verifiers.v1.utils.aio import run_shielded

from .compose_project import start_compose_project
from .compose_service import discover_services
from .runtime import AgentENVBackend, AgentENVConfig
from .templates import APT_MIRROR_SCRIPT


class _ComposeGuest(AgentENVBackend):
    """The owned VM. Service views borrow it and never delete it."""

    def __init__(self, config, spec, environment):
        # Service cwd is inside its container, not in envd's outer guest.
        super().__init__(config.model_copy(update={"workdir": None}))
        self.project_config = config
        self.spec = spec
        self.environment = environment
        self._owned_id: str | None = None

    async def start(self):
        await run_shielded(self._create_project())

    async def _create_project(self):
        self._owned_id = await start_compose_project(
            self.project_config, self.spec, self.environment
        )
        self.info.id = self._owned_id
        self._sandbox = await AsyncSandbox.connect(
            self._owned_id,
            api_key=os.environ["E2B_API_KEY"],
            api_url=self.config.api_url,
            sandbox_url=self.config.sandbox_url or self.config.api_url,
            timeout=self.config.initial_sandbox_timeout,
            request_timeout=30,
        )
        self._start_lease()

    async def teardown(self):
        await self._stop_lease()
        # connect can fail after create. The returned ID is sufficient to delete.
        if self._owned_id is not None:
            await AsyncSandbox.kill(
                self._owned_id,
                api_key=os.environ["E2B_API_KEY"],
                api_url=self.config.api_url,
                request_timeout=10,
            )
            self._owned_id = None
            self._sandbox = None

    def cleanup(self):
        self._cancel_lease()
        if self._owned_id is not None:
            Sandbox.kill(
                self._owned_id,
                api_key=os.environ["E2B_API_KEY"],
                api_url=self.config.api_url,
                request_timeout=10,
            )
            self._owned_id = None
            self._sandbox = None


class AgentENVDeployment(Deployment):
    def __init__(self, backend, *, spec=None, **kwargs):
        # Core's built-in Compose strategy runs on a local Docker daemon.
        # Keep the regular Deployment lifecycle and acquire the project via AgentENV.
        super().__init__(
            backend, spec=None if isinstance(spec, ComposeSpec) else spec, **kwargs
        )
        self.spec = spec
        self.guest: _ComposeGuest | None = None

    async def start(self):
        if not isinstance(self.spec, ComposeSpec):
            return await super().start()
        if self.borrowed_runtime is not None or self.tool_vms:
            raise ValueError(
                "AgentENV Compose needs its own guest for all project services"
            )
        self.guest = _ComposeGuest(self.backend.config, self.spec, self.env)
        try:
            await self.own(self.guest)
            self.target_backends = await discover_services(
                self.guest,
                workspace=self.spec.workspace,
                workdir=self.backend.config.workdir,
            )
            if self.spec.workspace not in self.target_backends:
                raise SandboxError(f"Missing Compose workspace {self.spec.workspace!r}")
            self.harness_backend = self.execution_backend = self.target_backends[
                self.spec.workspace
            ]
            if self.backend.config.env.get("APT_MIRROR_ROOT"):
                workspace = self.execution_backend.bind(env={}).with_user("root")
                result = await workspace.run(
                    ["/bin/sh", "-ec", "mkdir -p /var/tmp && export TMPDIR=/var/tmp\n" + APT_MIRROR_SCRIPT], {}
                )
                if result.exit_code:
                    raise SandboxError(
                        f"Unable to configure workspace APT sources: {result.stderr}"
                    )
        except BaseException:
            try:
                await self.close()
            except Exception:
                logging.getLogger(__name__).exception(
                    "Compose cleanup after startup failure"
                )
            raise

    async def stop_execution(self):
        if self.guest is None:
            return await super().stop_execution()
        # Verifiers can still collect evidence from named sidecars.
        await self.execution_backend.stop_container()

    async def prepare_verifier(self):
        if self.guest is None:
            return await super().prepare_verifier()
        await self.guest.stop()

    @asynccontextmanager
    async def verifier(self, config, env):
        source = (
            urlsplit(config.image or "") if isinstance(config, AgentENVConfig) else None
        )
        if (
            source is None
            or source.scheme != "file"
            or Path(source.path).name != "docker-compose.yaml"
        ):
            async with super().verifier(config, env) as runtime:
                yield runtime
            return
        path = Path(unquote(source.path))
        if source.netloc or not path.is_absolute():
            raise ValueError("Grader Compose source must be a local absolute file URI")
        root = path.parent.parent
        if path.parent.name == "tests":
            # A declared verifier OCI image may override main even when the
            # verifier ships sidecars. Use Harbor's image-precedence rules.
            from harbor.models.task.task import Task
            from harbor.models.task.verifier_mode import (
                resolve_verifier_environment_definition,
            )

            task = Task(root)
            definition = resolve_verifier_environment_definition(
                task.config, task.paths
            )
            image = definition.config.docker_image if definition is not None else None
            spec = ComposeSpec(
                str(root),
                file="tests/docker-compose.yaml",
                build_dockerfile=True,
                image_override=image is not None,
            )
        elif (
            isinstance(self.spec, ComposeSpec)
            and path == Path(self.spec.directory) / self.spec.file
        ):
            spec = self.spec
            image = self.backend.config.image
        else:
            raise ValueError(f"Unknown Harbor grading project: {path}")
        verifier = AgentENVBackend(config.model_copy(update={"image": image})).deploy(
            spec=spec, env=env
        )
        stack = await self.enter(AsyncExitStack())
        async with stack:
            stack.push_async_callback(verifier.close)
            await verifier.start()
            yield verifier.workspace
