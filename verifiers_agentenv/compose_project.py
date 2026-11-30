"""Build Harbor service images and start one native AgentENV Compose VM."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import shutil
import signal
import tempfile
import threading
from concurrent.futures import Future
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING

import yaml
from verifiers.v1.errors import SandboxError
from verifiers.v1.runtimes import PrimeConfig
from verifiers.v1.runtimes.compose import ComposeSpec, compose_project

from .templates import _configure_dockerfile, _context_hash, cli_environment

if TYPE_CHECKING:
    from .runtime import AgentENVConfig


_builds: dict[tuple[str, str, str], Future[dict[str, str]]] = {}
_build_lock = threading.Lock()


def _tail(stream) -> str:
    stream.seek(0, os.SEEK_END)
    stream.seek(max(0, stream.tell() - 12000))
    return stream.read().decode(errors="replace").strip()


async def _cli(aenv: str, args: list[str], env: dict[str, str], key: str) -> str:
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        proc = await asyncio.create_subprocess_exec(
            aenv,
            "compose",
            *args,
            env=env,
            stdout=stdout,
            stderr=stderr,
            start_new_session=True,
        )
        try:
            await proc.wait()
        except asyncio.CancelledError:
            # AgentENV handles SIGINT during guest bring-up and deletes the VM;
            # include any build/planner subprocesses that inherited its group.
            if proc.returncode is None:
                with suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGINT)
                try:
                    await asyncio.wait_for(proc.wait(), timeout=15)
                except TimeoutError:
                    with suppress(ProcessLookupError):
                        os.killpg(proc.pid, signal.SIGKILL)
                    await proc.wait()
            raise
        if proc.returncode:
            detail = (_tail(stderr) or _tail(stdout)).replace(key, "[redacted]")
            raise SandboxError(
                f"aenv compose {args[0]} exited {proc.returncode}: {detail}"
            )
        return _tail(stdout)


async def _build_images(
    path: Path,
    build_names: list[str],
    digest: str,
    config: AgentENVConfig,
    aenv: str,
    env: dict[str, str],
    key: str,
) -> dict[str, str]:
    # Identical rollouts share only the image digests, never the service
    # environment, volumes, or VM. Do not cache a failed build.
    cache_key = (config.api_url, hashlib.sha256(key.encode()).hexdigest(), digest)
    with _build_lock:
        owner = cache_key not in _builds
        future = _builds.setdefault(cache_key, Future())
    if not owner:
        return await asyncio.shield(asyncio.wrap_future(future))
    try:
        built = path.with_suffix(".built.json")
        async with asyncio.timeout(config.build_timeout):
            await _cli(
                aenv,
                [
                    "build",
                    "-f",
                    str(path),
                    "--name",
                    f"vf-{digest[:24]}",
                    "--output",
                    str(built),
                ],
                env,
                key,
            )
        services = json.loads(built.read_text())["services"]
        images = {name: services[name]["image"] for name in build_names}
        future.set_result(images)
        return images
    except BaseException as exc:
        future.set_exception(exc)
        raise
    finally:
        with _build_lock:
            _builds.pop(cache_key)


def _prepare_builds(
    document: dict, task_root: Path, project_dir: Path, config: AgentENVConfig
) -> tuple[list[str], str]:
    build_inputs = {}
    contexts = set()
    # The AgentENV planner interpolates this generated Compose document again.
    defaults = {name: value.replace("$", "$$") for name, value in config.env.items()}
    for name, service in document["services"].items():
        if defaults:
            service["environment"] = defaults | service.get("environment", {})
        for mount in service.get("volumes", []):
            if mount["type"] == "bind":
                source = Path(mount["source"])
                if not source.is_absolute() or source.is_relative_to(task_root.parent):
                    raise SandboxError(
                        f"AgentENV Compose cannot bind a client path: {source}"
                    )
        build = service.get("build")
        if build is None:
            continue
        if defaults:
            build["args"] = defaults | build.get("args", {})
        context = (project_dir / build.get("context", ".")).resolve(strict=True)
        dockerfile = (context / build.get("dockerfile", "Dockerfile")).resolve(
            strict=True
        )
        if not context.is_relative_to(task_root) or not dockerfile.is_relative_to(
            context
        ):
            raise SandboxError(
                f"Compose build for {name!r} must be inside the task context"
            )
        # The CLI resolves build paths from the generated project file.
        build["context"] = str(context.relative_to(task_root.parent))
        build["dockerfile"] = str(dockerfile.relative_to(context))
        build_inputs[name] = (build, service.get("pull_policy"))
        contexts.add((context, dockerfile))
    for dockerfile in sorted({dockerfile for _, dockerfile in contexts}):
        _configure_dockerfile(
            dockerfile,
            config.ubuntu_image,
            config.ubuntu_apt_mirror,
            env_names=config.env,
            curl_guard=True,
        )
    fingerprints = [
        (
            str(context.relative_to(task_root)),
            str(dockerfile.relative_to(context)),
            _context_hash(context, dockerfile=str(dockerfile.relative_to(context))),
        )
        for context, dockerfile in sorted(contexts)
    ]
    digest = hashlib.sha256(
        json.dumps([build_inputs, fingerprints], sort_keys=True).encode()
    ).hexdigest()
    return list(build_inputs), digest


async def start_compose_project(
    config: AgentENVConfig, spec: ComposeSpec, environment: dict[str, str]
) -> str:
    """Return the ID of a ready VM. The calling deployment owns deletion by ID."""
    if config.gpu and config.gpu != "0":
        raise SandboxError("AgentENV Compose does not support GPU requests")
    key = os.environ["E2B_API_KEY"]
    aenv = shutil.which(str(config.aenv))
    if not aenv or not Path(aenv).resolve().with_name("aenv-compose-plan").is_file():
        raise SandboxError(
            "Compose requires aenv >= 0.2.5 with its aenv-compose-plan executable"
        )

    # PrimeConfig selects Verifiers' isolated *client-side resolution*:
    # private task copy, bounded env_files, Harbor variables and named log
    # volumes. compose_project only runs docker compose config on this path.
    resolver = PrimeConfig(
        image=config.image or "", cpu=config.cpu or 1, memory=config.memory or 2
    )
    source = Path(spec.directory).resolve(strict=True)
    compose_file = (source / spec.file).resolve(strict=True)
    if not compose_file.is_relative_to(source):
        raise SandboxError("Compose file must belong to the Harbor task")
    # Unlike env_file, Docker config has no switch to skip reading label_file
    # before validation. AgentENV's planner also disallows this host input.
    authored = yaml.safe_load(compose_file.read_text())
    if any(
        "label_file" in (service or {}) for service in authored["services"].values()
    ):
        raise SandboxError("AgentENV Compose does not support label_file")

    async with compose_project(resolver, spec, environment) as project:
        # Preserve relative bind sources for the provider's guest-only bind
        # semantics. Ordinary config output silently turns them into host paths.
        document = json.loads(
            await project.run("config", "--no-path-resolution", "--format", "json")
        )
        main = document["services"][spec.workspace]
        if spec.image_override:
            main["image"] = config.image
            main.pop("build", None)
            main.pop("pull_policy", None)
        if config.workdir is not None:
            main["working_dir"] = config.workdir
        # Compose v5 emits empty IPAM even for the default bridge. The native
        # planner rejects custom IPAM and omits precisely this empty field.
        for network in document.get("networks", {}).values():
            if network.get("ipam") == {}:
                network.pop("ipam")
        task_root = (project.directory / "task").resolve()
        project_dir = (task_root / spec.file).parent
        build_names, digest = await asyncio.to_thread(
            _prepare_builds, document, task_root, project_dir, config
        )
        with tempfile.TemporaryDirectory(prefix="aenv-compose-auth-") as home:
            env = cli_environment(Path(home), config.api_url, key)
            path = project.directory / "compose.json"
            path.write_text(json.dumps(document))
            if build_names:
                images = await _build_images(
                    path, build_names, digest, config, aenv, env, key
                )
                for name, service in document["services"].items():
                    if name in images:
                        service["image"] = images[name]
                        del service["build"]
                    if service.get("pull_policy") == "build":
                        del service["pull_policy"]
                path.write_text(json.dumps(document))
            args = [
                "up",
                "-f",
                str(path),
                "--timeout",
                str(config.initial_sandbox_timeout),
                "--startup-timeout",
                str(math.ceil(config.build_timeout)),
            ]
            if config.compose_base_image:
                args.extend(["--base-image", config.compose_base_image])
            if config.cpu:
                args += ["--cpu", str(math.ceil(config.cpu))]
            if config.memory:
                args += ["--memory", str(math.ceil(config.memory * 1024))]
            if config.disk:
                args += ["--disk-size-mb", str(math.ceil(config.disk) * 1024)]
            async with asyncio.timeout(config.build_timeout):
                output = await _cli(aenv, args, env, key)
            sandbox_id = output.splitlines()[-1] if output else ""
            if not re.fullmatch(r"[A-Za-z0-9_-]+", sandbox_id):
                raise SandboxError("aenv compose up did not return a sandbox ID")
            return sandbox_id
