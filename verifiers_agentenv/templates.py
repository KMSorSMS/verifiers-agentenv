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
from concurrent.futures import Future
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlsplit

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Template:
    id: str
    status: str
    disk_mb: int


class BuildError(RuntimeError):
    """The native CLI reported a failed build or a concurrent alias claim."""


_terminal_flags = ("--start-cmd", "", "--ready-cmd", "true")
_pending: dict[tuple[str, str, str], Future[Template]] = {}
_guard = threading.Lock()


def _context_hash(context: Path) -> str:
    if not (context / "Dockerfile").is_file():
        raise FileNotFoundError(f"No Dockerfile in {context}")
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


def _configure_dockerfile(
    dockerfile: Path,
    image: str | None,
    apt_mirror: str | None,
) -> None:
    if not image and not apt_mirror:
        return
    content = dockerfile.read_text()
    first_stage = re.search(r"(?im)^[ \t]*FROM[ \t]+[^\n]+", content)
    if first_stage is None or not re.fullmatch(
        r"FROM[ \t]+ubuntu:24\.04[ \t]*", first_stage.group().strip(), re.IGNORECASE
    ):
        return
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
        from_line += f"\nRUN sed -i {sed} /etc/apt/sources.list.d/ubuntu.sources"
    dockerfile.write_text(
        content[: first_stage.start()] + from_line + content[first_stage.end() :]
    )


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
            )
            command = ["build", str(snapshot), "--progress", "plain"]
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

        candidate = alias
        template = await lookup(candidate)
        attempt = 1
        while template is not None and template.status == "error":
            attempt += 1
            candidate = f"{alias}-r{attempt}"
            template = await lookup(candidate)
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
                )
            except BuildError:
                # A different worker may have atomically claimed this exact alias.
                template = await lookup(candidate)
                if template is None or template.status == "error":
                    raise
            else:
                template = await lookup(candidate)
        async with asyncio.timeout(timeout):
            while template is not None and template.status in {"waiting", "building"}:
                await asyncio.sleep(3)
                template = await lookup(candidate)
        if template is None or template.status != "ready":
            raise RuntimeError(f"AgentENV alias {candidate} has no ready template")
        _log.info("Ready AgentENV template %s (%s)", candidate, template.id)
        future.set_result(template)
        return template
    except BaseException as exc:
        future.set_exception(exc)
        raise
    finally:
        with _guard:
            _pending.pop(key)
