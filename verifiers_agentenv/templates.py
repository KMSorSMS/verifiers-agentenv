"""Resolve or build the AgentENV template for a terminal-driven SETA task."""

from __future__ import annotations

import asyncio
import hashlib
import http.client
import json
import logging
import math
import os
import re
import shlex
import shutil
import stat
import sys
import tempfile
import threading
import time
from collections.abc import Iterable
from concurrent.futures import Future
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlsplit

from e2b_dockerfile_utils import parse_dockerfile_ast
from verifiers.v1.errors import SandboxError

_log = logging.getLogger(__name__)
APT_MIRROR_SCRIPT = Path(__file__).with_name("apt-mirror.sh").read_text()
_BUILD_CURLRC_DIR = "/etc/seta-build-curl"
_BUILD_CURLRC_SCRIPT = (
    # Guard build-time curl calls (e.g. uv installer) against silent TCP stalls.
    # Activated solely via build-time `ARG CURL_HOME`, so container runtime is unaffected.
    "if [ -d /etc ] && [ \"$(id -u)\" = 0 ]; then "
    f"mkdir -p {_BUILD_CURLRC_DIR} && chmod 0755 {_BUILD_CURLRC_DIR} && "
    f"printf '%s\n' "
    "'connect-timeout = 20' "
    "'speed-time = 30' "
    "'speed-limit = 10240' "
    "'retry = 3' "
    "'retry-delay = 3' "
    f"> {_BUILD_CURLRC_DIR}/.curlrc && chmod 0644 {_BUILD_CURLRC_DIR}/.curlrc; "
    "fi"
)


@dataclass(frozen=True)
class Template:
    id: str
    status: str
    disk_mb: int


class BuildError(SandboxError):
    """The native CLI reported a failed build or a concurrent alias claim."""


_terminal_flags = ("--start-cmd", "", "--ready-cmd", "true")
_proxy_args = {"http_proxy", "https_proxy", "ftp_proxy", "no_proxy", "all_proxy"}
_pending: dict[tuple[str, str, str], Future[Template]] = {}
_guard = threading.Lock()


def _context_hash(context: Path, *, dockerfile: str = "Dockerfile") -> str:
    if not (context / dockerfile).is_file():
        raise FileNotFoundError(f"No {dockerfile} in {context}")
    digest = hashlib.sha256(b"seta-context-v2\0")
    for path in sorted(context.rglob("*")):
        mode = path.lstat().st_mode
        digest.update(
            b"\0"
            + os.fsencode(path.relative_to(context))
            + b"\0"
            + str(mode).encode()
            + b"\0"
        )
        if stat.S_ISLNK(mode):
            digest.update(os.fsencode(os.readlink(path)))
        elif stat.S_ISREG(mode):
            with path.open("rb") as stream:
                content = hashlib.sha256()
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    content.update(chunk)
                digest.update(content.digest())
        elif not stat.S_ISDIR(mode):
            raise ValueError(f"Unsupported build-context file: {path}")
    return digest.hexdigest()


def _lookup(api_url: str, api_key: str, alias: str, timeout: float) -> Template | None:
    url = urlsplit(api_url)
    if (
        url.scheme not in {"http", "https"}
        or not url.hostname
        or url.username
        or url.password
        or url.query
        or url.fragment
    ):
        raise ValueError(
            "AgentENV API URL must be an HTTP(S) base URL without credentials, query or fragment"
        )
    scheme = (
        http.client.HTTPSConnection
        if url.scheme == "https"
        else http.client.HTTPConnection
    )
    connection = scheme(url.hostname, url.port, timeout=min(20, timeout))
    try:
        path = f"{url.path.rstrip('/')}/templates/aliases/{alias}"
        connection.request("GET", path, headers={"X-API-Key": api_key})
        response = connection.getresponse()
        if response.status == 404:
            return None
        if response.status != 200:
            raise RuntimeError(
                f"AgentENV alias lookup for {alias} returned HTTP {response.status}"
            )
        template_id = json.loads(response.read()).get("templateID")
        if not isinstance(template_id, str) or not template_id:
            raise RuntimeError(f"AgentENV returned an invalid templateID for {alias}")
        connection.request(
            "GET",
            f"{url.path.rstrip('/')}/templates/{template_id}",
            headers={"X-API-Key": api_key},
        )
        response = connection.getresponse()
        if response.status != 200:
            raise RuntimeError(
                f"AgentENV template lookup for {alias} returned HTTP {response.status}"
            )
        builds = json.loads(response.read()).get("builds") or []
        build = next((b for b in builds if b["buildID"] == template_id), {})
        status = build.get("status")
        if status not in {"ready", "error", "waiting", "building"}:
            raise RuntimeError(
                f"AgentENV returned an invalid build status for {alias}: {status}"
            )
        return Template(template_id, status, build.get("diskSizeMB") or 0)
    finally:
        connection.close()


def _configure_ubuntu(
    content: str,
    image: str | None,
    apt_mirror: str | None,
) -> str:
    first_stage = re.search(r"(?im)^[ \t]*FROM[ \t]+[^\r\n]+", content)
    if first_stage is None or not re.fullmatch(
        r"FROM[ \t]+ubuntu:24\.04[ \t]*", first_stage.group().strip(), re.IGNORECASE
    ):
        return content
    base = image or "ubuntu:24.04"
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9./:@_-]+", base):
        raise ValueError("Invalid Ubuntu image reference")
    from_line = f"FROM {base}"
    if apt_mirror:
        mirror = apt_mirror.rstrip("/")
        if not re.fullmatch(r"https?://[a-zA-Z0-9][a-zA-Z0-9.:/_-]+", mirror):
            raise ValueError("Invalid Ubuntu APT mirror URL")
        sed = shlex.quote(
            f"s|http://archive.ubuntu.com/ubuntu|{mirror}|g; "
            f"s|http://security.ubuntu.com/ubuntu|{mirror}|g"
        )
        newline = "\r\n" if content.startswith("\r\n", first_stage.end()) else "\n"
        from_line += f"{newline}RUN sed -i {sed} /etc/apt/sources.list.d/ubuntu.sources"
    return content[: first_stage.start()] + from_line + content[first_stage.end() :]


def _configure_dockerfile(
    dockerfile: Path,
    image: str | None,
    apt_mirror: str | None,
    env_names: Iterable[str] = (),
    *,
    curl_guard: bool = False,
) -> None:
    # BuildKit already provides proxy arguments to RUN without an ARG instruction.
    names = sorted(name for name in env_names if name.lower() not in _proxy_args)
    if not (image or apt_mirror or names or curl_guard):
        return
    original = dockerfile.read_bytes().decode("utf-8", "surrogateescape")
    content = original
    use_apt_root = "APT_MIRROR_ROOT" in names
    use_curl_guard = curl_guard and "CURL_HOME" not in names
    if use_apt_root:
        apt_mirror = None  # Apply the generic mirror to the original upstream URLs.
    if image or apt_mirror:
        content = _configure_ubuntu(content, image, apt_mirror)
    if names or use_curl_guard:
        lines = content.split("\n")
        insertions = []
        needs_mirror = False
        needs_curlrc = False
        for instruction in parse_dockerfile_ast(content).instructions:
            if instruction.name == "FROM":
                args = [f"ARG {name}" for name in names]
                if use_curl_guard:
                    args.append(f"ARG CURL_HOME={_BUILD_CURLRC_DIR}")
                insertions.append((instruction.end_line, args))
                needs_mirror = use_apt_root
                needs_curlrc = use_curl_guard
            elif instruction.name == "USER":
                needs_mirror = use_apt_root
                needs_curlrc = use_curl_guard
            elif (needs_mirror or needs_curlrc) and instruction.name == "RUN":
                # Stages without a shell (e.g. scratch) can still run static binaries.
                if instruction.json and Path(instruction.args[0]).name not in {
                    "apt", "apt-get", "sh", "bash", "dash",
                }:
                    continue
                prep = []
                if needs_mirror:
                    prep.append("RUN " + json.dumps(["/bin/sh", "-ec", APT_MIRROR_SCRIPT]))
                    needs_mirror = False
                if needs_curlrc:
                    prep.append("RUN " + json.dumps(["/bin/sh", "-ec", _BUILD_CURLRC_SCRIPT]))
                    needs_curlrc = False
                insertions.append((instruction.start_line - 1, prep))
        for index, instructions in reversed(insertions):
            cr = "\r" if lines[max(0, index - 1)].endswith("\r") else ""
            lines[index:index] = [line + cr for line in instructions]
        content = "\n".join(lines)
    if content != original:
        dockerfile.write_bytes(content.encode("utf-8", "surrogateescape"))


def cli_environment(root: Path, api_url: str, api_key: str) -> dict[str, str]:
    config = root / "config"
    # aenv's Rust ProjectDirs uses XDG_CONFIG_HOME on Linux and HOME on macOS.
    profile = (
        root / "Library/Application Support" if sys.platform == "darwin" else config
    ) / "aenv"
    profile.mkdir(parents=True, mode=0o700)
    with os.fdopen(
        os.open(
            profile / "credentials", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600
        ),
        "w",
    ) as f:
        f.write(
            "url = "
            + json.dumps(api_url, ensure_ascii=False)
            + "\napi_key = "
            + json.dumps(api_key, ensure_ascii=False)
            + "\n"
        )
    env = {
        k: v
        for k, v in os.environ.items()
        if k.lower()
        in {
            "path",
            "lang",
            "lc_all",
            "ssl_cert_file",
            "ssl_cert_dir",
            "http_proxy",
            "https_proxy",
            "no_proxy",
            "all_proxy",
        }
    }
    env.update(HOME=str(root), XDG_CONFIG_HOME=str(config))
    return env


async def _build(
    context: Path | None,
    source: str,
    digest: str,
    alias: str,
    api_url: str,
    api_key: str,
    aenv: Path,
    seconds: int,
    ubuntu_image: str | None,
    ubuntu_apt_mirror: str | None,
    flags: list[str],
    build_env: dict[str, str],
) -> None:
    with tempfile.TemporaryDirectory(prefix="seta-aenv-") as tmp:
        root = Path(tmp)
        if context is None:
            command = ["pull", source]
        else:
            snapshot = root / "context"
            await asyncio.to_thread(shutil.copytree, context, snapshot, symlinks=True)
            if (
                not (snapshot / "Dockerfile")
                .resolve(strict=True)
                .is_relative_to(snapshot)
            ):
                raise ValueError("Dockerfile must be within its build context")
            if await asyncio.to_thread(_context_hash, snapshot) != digest:
                raise RuntimeError(f"Task context changed while preparing {alias}")
            await asyncio.to_thread(
                _configure_dockerfile,
                snapshot / "Dockerfile",
                ubuntu_image,
                ubuntu_apt_mirror,
                build_env,
                curl_guard=True,
            )
            command = ["build", str(snapshot), "--progress", "plain"]
            for name, value in sorted(build_env.items()):
                command.extend(["--build-arg", f"{name}={value}"])
        env = cli_environment(root, api_url, api_key)
        _log.info("Building AgentENV template %s", alias)
        with tempfile.TemporaryFile() as output:
            child = await asyncio.create_subprocess_exec(
                str(aenv),
                *command,
                "--name",
                alias,
                "--timeout",
                str(seconds),
                *flags,
                env=env,
                stdout=output,
                stderr=asyncio.subprocess.STDOUT,
            )
            try:
                # The CLI waits for publication and owns the builder timeout.
                status = await child.wait()
            except asyncio.CancelledError:
                if child.returncode is None:
                    try:
                        child.terminate()
                    except ProcessLookupError:
                        pass
                    try:
                        await asyncio.wait_for(child.wait(), timeout=12)
                    except TimeoutError:
                        child.kill()
                        await child.wait()
                raise
            if status:
                output.seek(0, os.SEEK_END)
                output.seek(max(0, output.tell() - 12000))
                tail = (
                    output.read()
                    .decode(errors="replace")
                    .replace(api_key, "[redacted]")
                )
                raise BuildError(f"AgentENV build for {alias} exited {status}\n{tail}")


async def ensure_template(
    *,
    source: str,
    api_url: str,
    api_key: str,
    aenv: Path,
    timeout: float,
    cpu: float | None = None,
    memory: float | None = None,
    terminal_only: bool = False,
    ubuntu_image: str | None = None,
    ubuntu_apt_mirror: str | None = None,
    env: dict[str, str] | None = None,
    build_retries: int = 1,
    retry_delay_s: float = 5.0,
) -> Template:
    """Resolve a Harbor build context or OCI image to a committed AgentENV template."""
    if not api_key or not math.isfinite(timeout) or not 0 < timeout <= 86400:
        raise ValueError(
            "Provide an API key and a build timeout of at most 86400 seconds"
        )
    context = None
    if source.startswith("file:"):
        uri = urlsplit(source)
        if uri.netloc or uri.query or uri.fragment or not uri.path.startswith("/"):
            raise ValueError(
                f"Expected an absolute local build context URI: {source!r}"
            )
        context = Path(unquote(uri.path)).resolve(strict=True)
        digest = await asyncio.to_thread(_context_hash, context)
        label = context.parent.name
    else:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/@-]*", source):
            raise ValueError(f"Invalid OCI image reference: {source!r}")
        digest = source
        label = source.rsplit("/", 1)[-1]
    flags = list(_terminal_flags) if terminal_only else []
    if cpu is not None:
        flags.extend(["--cpu", str(math.ceil(cpu))])
    if memory is not None:
        flags.extend(["--memory", str(math.ceil(memory * 1024))])
    options = [digest, context is not None, flags, ubuntu_image, ubuntu_apt_mirror]
    if context is not None:
        options.append(_BUILD_CURLRC_SCRIPT)
        if env:
            options.append(sorted(env.items()))
            if "APT_MIRROR_ROOT" in env:
                options.append(APT_MIRROR_SCRIPT)
    key_hash = hashlib.sha256(json.dumps(options).encode()).hexdigest()[:24]
    label = re.sub(r"[^a-z0-9_-]+", "-", label.lower()).strip("-_")[:40] or "task"
    alias = f"seta-{label}-{key_hash}"
    api_url = api_url.rstrip("/")
    key = (api_url, hashlib.sha256(api_key.encode()).hexdigest(), alias)
    with _guard:
        future = _pending.get(key)
        if future is None:
            future = _pending[key] = Future()
            leader = True
        else:
            leader = False
    if not leader:
        return await asyncio.shield(asyncio.wrap_future(future))
    try:

        async def lookup(name: str) -> Template | None:
            return await asyncio.to_thread(_lookup, api_url, api_key, name, timeout)

        max_retry_elapsed = max(1.0, min(600.0, timeout * 0.5))
        candidate = alias
        template: Template | None = None
        for build_try in range(build_retries + 1):
            candidate = alias
            template = await lookup(candidate)
            attempt = 1
            while template is not None and template.status == "error":
                attempt += 1
                candidate = f"{alias}-r{attempt}"
                template = await lookup(candidate)
            started = time.monotonic()
            if template is None:
                try:
                    await _build(
                        context,
                        source,
                        digest,
                        candidate,
                        api_url,
                        api_key,
                        aenv,
                        math.ceil(timeout),
                        ubuntu_image,
                        ubuntu_apt_mirror,
                        flags,
                        env or {},
                    )
                except BuildError as exc:
                    elapsed = time.monotonic() - started
                    # A different worker may have atomically claimed this exact alias.
                    template = await lookup(candidate)
                    if template is None or template.status == "error":
                        if build_try >= build_retries or elapsed >= max_retry_elapsed:
                            raise
                        first_line = str(exc).splitlines()[0] if str(exc) else "build failed"
                        _log.warning(
                            "AgentENV build for %s failed in %.1fs (attempt %d/%d); "
                            "retrying in %.0fs: %s",
                            candidate,
                            elapsed,
                            build_try + 1,
                            build_retries + 1,
                            retry_delay_s,
                            first_line,
                        )
                        if retry_delay_s > 0:
                            await asyncio.sleep(retry_delay_s)
                        continue
                else:
                    template = await lookup(candidate)
            async with asyncio.timeout(timeout):
                while template is not None and template.status in {"waiting", "building"}:
                    await asyncio.sleep(3)
                    template = await lookup(candidate)
            if template is not None and template.status == "ready":
                break
            elapsed = time.monotonic() - started
            if build_try >= build_retries or elapsed >= max_retry_elapsed:
                break
            _log.warning(
                "AgentENV template %s ended with status=%s after %.1fs (attempt %d/%d); "
                "retrying in %.0fs",
                candidate,
                template.status if template is not None else "missing",
                elapsed,
                build_try + 1,
                build_retries + 1,
                retry_delay_s,
            )
            if retry_delay_s > 0:
                await asyncio.sleep(retry_delay_s)
        if template is None or template.status != "ready":
            raise BuildError(
                f"AgentENV alias {candidate} has no ready template "
                f"(status={template.status if template is not None else 'missing'})"
            )
        _log.info("Ready AgentENV template %s (%s)", candidate, template.id)
        future.set_result(template)
        return template
    except BaseException as exc:
        future.set_exception(exc)
        raise
    finally:
        with _guard:
            _pending.pop(key)
