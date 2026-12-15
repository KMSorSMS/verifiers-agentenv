"""Resolve or build the AgentENV template for a terminal-driven SETA task."""

from __future__ import annotations

import asyncio
import hashlib
import http.client
import json
import logging
import math
import os
import random
import re
import signal
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import weakref
import time
from collections.abc import Iterable, Mapping, Sequence
from concurrent.futures import Future
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import BinaryIO
from urllib.parse import unquote, urlsplit

from e2b_dockerfile_utils import parse_dockerfile_ast
from verifiers.v1.errors import SandboxError
from verifiers.v1.utils.aio import run_shielded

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
    updated_at: float | None = None


@dataclass(frozen=True)
class DockerfileEntrypoint:
    argv: tuple[str, ...]
    shell: bool = False
    user: str | None = None


class BuildError(SandboxError):
    """The native CLI reported a failed build or a concurrent alias claim."""


_terminal_flags = ("--start-cmd", "", "--ready-cmd", "true")
_proxy_args = {"http_proxy", "https_proxy", "ftp_proxy", "no_proxy", "all_proxy"}
_pending: dict[tuple[str, str, str], Future[Template]] = {}
_guard = threading.Lock()
_build_semaphores: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[tuple[str, int], asyncio.Semaphore]]" = (
    weakref.WeakKeyDictionary()
)


def _get_build_semaphore(api_url: str, max_concurrent_builds: int) -> asyncio.Semaphore | None:
    if max_concurrent_builds <= 0:
        return None
    loop = asyncio.get_running_loop()
    per_loop = _build_semaphores.setdefault(loop, {})
    key = (api_url.rstrip("/"), int(max_concurrent_builds))
    sem = per_loop.get(key)
    if sem is None:
        sem = per_loop[key] = asyncio.Semaphore(int(max_concurrent_builds))
    return sem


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
        updated_at: float | None = None
        ts_raw = build.get("updatedAt") or build.get("createdAt")
        if isinstance(ts_raw, str) and ts_raw:
            try:
                updated_at = datetime.fromisoformat(
                    ts_raw.replace("Z", "+00:00")
                ).timestamp()
            except ValueError:
                updated_at = None
        return Template(template_id, status, build.get("diskSizeMB") or 0, updated_at)
    finally:
        connection.close()


def _delete_template(
    api_url: str, api_key: str, template_id: str, timeout: float
) -> bool:
    """Best-effort delete of a failed or zombie AgentENV template."""
    url = urlsplit(api_url)
    if url.scheme not in {"http", "https"} or not url.hostname:
        return False
    scheme = (
        http.client.HTTPSConnection
        if url.scheme == "https"
        else http.client.HTTPConnection
    )
    connection = scheme(url.hostname, url.port, timeout=min(20, timeout))
    try:
        path = f"{url.path.rstrip('/')}/templates/{template_id}"
        connection.request("DELETE", path, headers={"X-API-Key": api_key})
        response = connection.getresponse()
        response.read()
        return response.status in {200, 204, 404}
    except Exception as exc:
        _log.debug("Failed to delete zombie AgentENV template %s: %s", template_id, exc)
        return False
    finally:
        connection.close()


def _is_alias_conflict(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return ("alias" in msg or "template" in msg) and any(
        token in msg for token in ("exist", "already", "conflict", "409")
    )


def _is_rate_limit_error(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return any(
        token in msg
        for token in (
            "http 429",
            "status 429",
            "429:",
            "too many requests",
            "concurrent build limit",
            "rate limit",
        )
    )


def _is_transient_lookup_error(exc: BaseException) -> bool:
    if isinstance(exc, (TimeoutError, OSError, http.client.HTTPException)):
        return True
    msg = str(exc).lower()
    return any(code in msg for code in ("http 429", "http 500", "http 502", "http 503", "http 504"))


def _is_non_retryable_build_error(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return any(
        token in msg
        for token in (
            "403 forbidden",
            "not in the allowlist",
            "no space left on device",
            "manifest unknown",
            "pull access denied",
        )
    )


def _error_summary(exc: BaseException) -> str:
    lines = [line.strip() for line in str(exc).splitlines() if line.strip()]
    if not lines:
        return "build failed"
    if len(lines) == 1:
        return lines[0][:300]
    first = lines[0][:200]
    root_lines = [
        line
        for line in lines[1:]
        if any(
            tok in line
            for tok in (
                "ERROR:",
                "403 Forbidden",
                "allowlist",
                "No space left on device",
                "manifest unknown",
                "pull access denied",
                "denied:",
            )
        )
    ]
    if root_lines:
        detail = " | ".join(root_lines[:2])[:360]
        return f"{first} | {detail}"
    tail = lines[-1][:240]
    if tail == first:
        return first
    return f"{first} | {tail}"


_INLINE_APT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"https?://(?:deb|security)\.debian\.org/debian-security(?=[/\s'\"\n]|$)",
            re.IGNORECASE,
        ),
        "/debian-security",
    ),
    (
        re.compile(
            r"https?://(?:deb|ftp(?:\.[a-z]{2})?)\.debian\.org/debian(?=[/\s'\"\n]|$)",
            re.IGNORECASE,
        ),
        "/debian",
    ),
    (
        re.compile(
            r"https?://(?:(?:[a-z]{2}\.)?archive|security)\.ubuntu\.com/ubuntu(?=[/\s'\"\n]|$)",
            re.IGNORECASE,
        ),
        "/ubuntu",
    ),
    (
        re.compile(
            r"https?://ports\.ubuntu\.com/ubuntu-ports(?=[/\s'\"\n]|$)",
            re.IGNORECASE,
        ),
        "/ubuntu-ports",
    ),
)
_ASTRAL_UV_VERSIONED = re.compile(
    r"https?://astral\.sh/uv/([0-9][0-9A-Za-z._-]*)/install\.sh(?=[/\s'\"|;&\n]|$)"
)
_ASTRAL_UV_LATEST = re.compile(
    r"https?://astral\.sh/uv/install\.sh(?=[/\s'\"|;&\n]|$)"
)


def _rewrite_inline_mirrors(content: str, env_values: Mapping[str, str]) -> str:
    apt_root = (env_values.get("APT_MIRROR_ROOT") or "").strip().rstrip("/")
    if apt_root and re.fullmatch(r"https?://[a-zA-Z0-9][a-zA-Z0-9.:/_-]+", apt_root):
        for pattern, suffix in _INLINE_APT_PATTERNS:
            content = pattern.sub(f"{apt_root}{suffix}", content)
    uv_gh = (env_values.get("UV_INSTALLER_GITHUB_BASE_URL") or "").strip().rstrip("/")
    if uv_gh and re.fullmatch(r"https?://[a-zA-Z0-9][a-zA-Z0-9.:/_-]+", uv_gh):
        content = _ASTRAL_UV_VERSIONED.sub(
            rf"{uv_gh}/astral-sh/uv/releases/download/\1/uv-installer.sh", content
        )
        content = _ASTRAL_UV_LATEST.sub(
            f"{uv_gh}/astral-sh/uv/releases/latest/download/uv-installer.sh", content
        )
    return content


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


_OCI_IMAGE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/@-]*")
_IMAGE_PREFIX_SRC_RE = re.compile(r"^[A-Za-z0-9_.:/@-]+$")
_IMAGE_PREFIX_DST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/@-]*$")
_FROM_IMAGE_LINE = re.compile(
    r"(?im)^([ \t]*FROM[ \t]+(?:--platform=\S+[ \t]+)?)([^\s]+)"
)


def normalize_image_prefix_rewrites(
    image_prefix_rewrites: Mapping[str, str] | None,
) -> dict[str, str]:
    """Validate and normalize OCI/Dockerfile image prefix rewrites (shared by config and builder)."""
    if not image_prefix_rewrites:
        return {}
    normalized: dict[str, str] = {}
    for raw_src, raw_dst in image_prefix_rewrites.items():
        if not raw_src or not raw_dst:
            raise ValueError(
                f"Invalid image_prefix_rewrites entry: {raw_src!r} -> {raw_dst!r} "
                "(source and target prefixes must be non-empty)"
            )
        if not _IMAGE_PREFIX_SRC_RE.fullmatch(raw_src) or not _IMAGE_PREFIX_DST_RE.fullmatch(raw_dst):
            raise ValueError(
                f"Invalid image_prefix_rewrites entry: {raw_src!r} -> {raw_dst!r} "
                "(expected valid OCI reference prefixes without whitespace)"
            )
        # Canonicalize explicit docker.io/<repo> keys onto <repo> so Dockerfile FROM
        # and direct OCI pulls share identical matching semantics, while keeping bare
        # "docker.io/" distinct as a lowest-specificity fallback.
        if raw_src.lower().startswith("docker.io/"):
            rest = raw_src[len("docker.io/") :]
            src = rest if rest else "docker.io/"
        else:
            src = raw_src
        prev = normalized.get(src)
        if prev is not None and prev != raw_dst:
            raise ValueError(
                f"Conflicting image_prefix_rewrites entries for {src!r}: {prev!r} vs {raw_dst!r}"
            )
        normalized[src] = raw_dst
    return normalized


def _ordered_image_rewrites(
    image_prefix_rewrites: Mapping[str, str] | None,
) -> list[tuple[str, str]]:
    normalized = normalize_image_prefix_rewrites(image_prefix_rewrites)
    if not normalized:
        return []
    # Repo-specific prefixes always rank above bare "docker.io/", longest first.
    return sorted(
        normalized.items(),
        key=lambda kv: (kv[0] != "docker.io/", len(kv[0]), kv[0]),
        reverse=True,
    )


def _rewrite_image_ref(
    image: str,
    ordered: Sequence[tuple[str, str]],
) -> tuple[str, tuple[str, str] | None]:
    if not ordered:
        return image, None
    has_docker_io = image.lower().startswith("docker.io/")
    normalized = image[len("docker.io/") :] if has_docker_io else image
    for src, dst in ordered:
        if src == "docker.io/":
            if has_docker_io:
                return f"{dst}{normalized}", (src, dst)
        elif normalized.startswith(src):
            return f"{dst}{normalized[len(src):]}", (src, dst)
    return image, None


def _rewrite_from_prefixes(
    content: str,
    image_prefix_rewrites: Mapping[str, str] | None,
) -> tuple[str, list[tuple[str, str]]]:
    ordered = _ordered_image_rewrites(image_prefix_rewrites)
    if not ordered:
        return content, []
    matched: list[tuple[str, str]] = []

    def _sub(match: re.Match[str]) -> str:
        prefix, img = match.group(1), match.group(2)
        rewritten, pair = _rewrite_image_ref(img, ordered)
        if pair is not None:
            if pair not in matched:
                matched.append(pair)
            return f"{prefix}{rewritten}"
        return match.group(0)

    rewritten = _FROM_IMAGE_LINE.sub(_sub, content)
    return rewritten, sorted(matched)


_HTTP_URL_PREFIX_RE = re.compile(r"^https?://[A-Za-z0-9][A-Za-z0-9._~:/@%+-]*$")


def normalize_build_url_rewrites(
    build_url_rewrites: Mapping[str, str] | None,
) -> dict[str, str]:
    """Validate and normalize HTTP(S) URL prefix rewrites (shared by config and builder)."""
    if not build_url_rewrites:
        return {}
    normalized: dict[str, str] = {}
    for raw_src, raw_dst in build_url_rewrites.items():
        src = raw_src.strip().rstrip("/")
        dst = raw_dst.strip().rstrip("/")
        if not _HTTP_URL_PREFIX_RE.fullmatch(src) or not _HTTP_URL_PREFIX_RE.fullmatch(dst):
            raise ValueError(
                f"Invalid build_url_rewrites entry: {raw_src!r} -> {raw_dst!r} "
                "(expected quote-free HTTP(S) URLs without whitespace)"
            )
        prev = normalized.get(src)
        if prev is not None and prev != dst:
            raise ValueError(f"Conflicting build_url_rewrites targets for {src!r}")
        normalized[src] = dst
    return normalized


def _rewrite_build_urls(
    content: str,
    build_url_rewrites: Mapping[str, str] | None,
) -> tuple[str, list[tuple[str, str]]]:
    """Rewrite matching HTTP(S) URL prefixes in non-comment Dockerfile lines in a single pass.

    Matches longest-prefix-first with left and right URL boundaries so proxy-prefixed
    URLs, rewritten destinations, comment lines, and unrelated hosts stay intact.
    """
    normalized = normalize_build_url_rewrites(build_url_rewrites)
    if not normalized:
        return content, []
    ordered = sorted(normalized.items(), key=lambda kv: len(kv[0]), reverse=True)
    alt = "|".join(re.escape(src) for src, _ in ordered)
    pattern = re.compile(
        r"(?<![A-Za-z0-9./])(" + alt + r")(?=$|[/\s'\"\\|;&),}?#`><\]])"
    )
    matched: set[tuple[str, str]] = set()

    def _sub(match: re.Match[str]) -> str:
        src = match.group(1)
        dst = normalized[src]
        matched.add((src, dst))
        return dst

    out_lines: list[str] = []
    for line in content.splitlines(keepends=True):
        if line.lstrip().startswith("#"):
            out_lines.append(line)
        else:
            out_lines.append(pattern.sub(_sub, line))
    return "".join(out_lines), sorted(matched)


def _configure_dockerfile(
    dockerfile: Path,
    image: str | None,
    apt_mirror: str | None,
    env_names: Iterable[str] = (),
    *,
    curl_guard: bool = False,
    image_prefix_rewrites: Mapping[str, str] | None = None,
    build_url_rewrites: Mapping[str, str] | None = None,
) -> None:
    # BuildKit already provides proxy arguments to RUN without an ARG instruction.
    names = sorted(name for name in env_names if name.lower() not in _proxy_args)
    if not (
        image
        or apt_mirror
        or names
        or curl_guard
        or image_prefix_rewrites
        or build_url_rewrites
    ):
        return
    original = dockerfile.read_bytes().decode("utf-8", "surrogateescape")
    content = original
    use_apt_root = "APT_MIRROR_ROOT" in names
    use_curl_guard = curl_guard and "CURL_HOME" not in names
    if use_apt_root:
        apt_mirror = None  # Apply the generic mirror to the original upstream URLs.
    if image or apt_mirror:
        content = _configure_ubuntu(content, image, apt_mirror)
    if image_prefix_rewrites:
        content, _ = _rewrite_from_prefixes(content, image_prefix_rewrites)
    if build_url_rewrites:
        content, _ = _rewrite_build_urls(content, build_url_rewrites)
    if isinstance(env_names, Mapping):
        content = _rewrite_inline_mirrors(content, env_names)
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
                    "apt", "apt-get", "apk", "dnf", "yum", "microdnf", "sh", "bash", "dash", "ash",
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


def _kill_process_group(pid: int, sig: int) -> None:
    try:
        os.killpg(pid, sig)
    except ProcessLookupError:
        return
    except PermissionError:
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            return


def _terminate_popen_sync(
    proc: subprocess.Popen[bytes], *, grace_s: float = 12.0
) -> None:
    if proc.poll() is not None:
        return
    _kill_process_group(proc.pid, signal.SIGTERM)
    try:
        proc.wait(timeout=grace_s)
    except subprocess.TimeoutExpired:
        _kill_process_group(proc.pid, signal.SIGKILL)
        proc.wait()


def _read_output_tail(
    output: BinaryIO, api_key: str, *, max_bytes: int = 12000
) -> str:
    output.seek(0, os.SEEK_END)
    output.seek(max(0, output.tell() - max_bytes))
    return output.read().decode(errors="replace").replace(api_key, "[redacted]")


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
    image_prefix_rewrites: Mapping[str, str] | None = None,
    build_url_rewrites: Mapping[str, str] | None = None,
) -> None:
    tmp = await asyncio.to_thread(tempfile.mkdtemp, prefix="seta-aenv-")
    spawn_task: asyncio.Task[None] | None = None
    output: BinaryIO | None = None
    try:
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
                image_prefix_rewrites=image_prefix_rewrites,
                build_url_rewrites=build_url_rewrites,
            )
            command = ["build", str(snapshot), "--progress", "plain"]
            for name, value in sorted(build_env.items()):
                command.extend(["--build-arg", f"{name}={value}"])
        env = await asyncio.to_thread(cli_environment, root, api_url, api_key)
        _log.info("Building AgentENV template %s", alias)
        argv = [
            str(aenv),
            *command,
            "--name",
            alias,
            "--timeout",
            str(seconds),
            *flags,
        ]

        # Spawn via a worker thread rather than asyncio.create_subprocess_exec:
        # Popen blocks synchronously waiting for child execve() on errpipe, which
        # stalls the entire event loop if the `aenv` binary lives on a busy NFS.
        lock = threading.Lock()
        cancelled = False
        spawned: tuple[subprocess.Popen[bytes], BinaryIO] | None = None

        def _spawn() -> None:
            nonlocal spawned
            out = tempfile.TemporaryFile()
            with lock:
                if cancelled:
                    out.close()
                    return
            try:
                p = subprocess.Popen(
                    argv,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=out,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            except BaseException:
                out.close()
                raise
            with lock:
                if cancelled:
                    kill_now = True
                else:
                    spawned = (p, out)
                    kill_now = False
            if kill_now:
                try:
                    _terminate_popen_sync(p)
                finally:
                    out.close()

        async def _reap_late_spawn() -> None:
            nonlocal cancelled, spawned
            with lock:
                cancelled = True
                late = spawned
                spawned = None
            if late is not None:
                late_proc, late_out = late
                try:
                    await run_shielded(
                        asyncio.to_thread(_terminate_popen_sync, late_proc)
                    )
                finally:
                    await run_shielded(asyncio.to_thread(late_out.close))

        wall_timeout = seconds + 60
        deadline = time.monotonic() + wall_timeout
        spawn_task = asyncio.create_task(asyncio.to_thread(_spawn))
        try:
            await asyncio.wait_for(asyncio.shield(spawn_task), timeout=wall_timeout)
        except TimeoutError:
            await _reap_late_spawn()
            raise BuildError(
                f"AgentENV build for {alias} exceeded wall-clock guard ({wall_timeout}s)"
            ) from None
        except BaseException:
            await _reap_late_spawn()
            raise

        with lock:
            claimed = spawned
            spawned = None
        assert claimed is not None
        proc, output = claimed
        wait_task = asyncio.create_task(asyncio.to_thread(proc.wait))

        async def _terminate_child() -> None:
            if wait_task.done() or proc.returncode is not None:
                return
            _kill_process_group(proc.pid, signal.SIGTERM)
            try:
                await asyncio.wait_for(asyncio.shield(wait_task), timeout=12)
            except TimeoutError:
                _kill_process_group(proc.pid, signal.SIGKILL)
                await run_shielded(wait_task)
            except asyncio.CancelledError:
                # Escalate immediately on a second cancellation while still
                # shielding wait_task reaping so no orphan process leaks.
                _kill_process_group(proc.pid, signal.SIGKILL)
                await run_shielded(wait_task)
                raise

        try:
            # The CLI owns the builder timeout; keep a Python wall-clock backstop
            # in case the CLI hangs on a stalled tunnel socket.
            remaining = max(0.0, deadline - time.monotonic())
            status = await asyncio.wait_for(
                asyncio.shield(wait_task), timeout=remaining
            )
        except TimeoutError:
            await _terminate_child()
            raise BuildError(
                f"AgentENV build for {alias} exceeded wall-clock guard ({wall_timeout}s)"
            ) from None
        except BaseException:
            await _terminate_child()
            raise
        if status:
            tail = await asyncio.to_thread(_read_output_tail, output, api_key)
            raise BuildError(f"AgentENV build for {alias} exited {status}\n{tail}")
    finally:
        try:
            if output is not None:
                await run_shielded(asyncio.to_thread(output.close))
        finally:
            if spawn_task is None or spawn_task.done():
                if spawn_task is not None and not spawn_task.cancelled():
                    spawn_task.exception()
                await run_shielded(asyncio.to_thread(shutil.rmtree, tmp, True))
            else:
                def _deferred_rmtree(fut: asyncio.Future[object]) -> None:
                    if not fut.cancelled():
                        fut.exception()
                    threading.Thread(
                        target=shutil.rmtree, args=(tmp, True), daemon=True
                    ).start()

                spawn_task.add_done_callback(_deferred_rmtree)


def _resolve_local_context(source: str) -> Path | None:
    if not source.startswith("file:"):
        return None
    uri = urlsplit(source)
    if uri.netloc or uri.query or uri.fragment or not uri.path.startswith("/"):
        raise ValueError(
            f"Expected an absolute local build context URI: {source!r}"
        )
    return Path(unquote(uri.path)).resolve(strict=True)


_DEFAULT_SHELL: tuple[str, ...] = ("/bin/sh", "-c")


def parse_dockerfile_entrypoint(source: str) -> DockerfileEntrypoint | None:
    """Return the final-stage ENTRYPOINT and USER of a local Dockerfile context."""
    context = _resolve_local_context(source)
    if context is None:
        return None
    dockerfile = context / "Dockerfile"
    if not dockerfile.is_file():
        return None
    resolved = dockerfile.resolve(strict=True)
    if not resolved.is_relative_to(context):
        raise ValueError("Dockerfile must be within its build context")
    content = resolved.read_bytes().decode("utf-8", "surrogateescape")
    stages: dict[
        str, tuple[tuple[tuple[str, ...], bool] | None, str | None, tuple[str, ...]]
    ] = {}
    stage_name: str | None = None
    entrypoint: tuple[tuple[str, ...], bool] | None = None
    user: str | None = None
    shell_cmd: tuple[str, ...] = _DEFAULT_SHELL
    for instruction in parse_dockerfile_ast(content).instructions:
        if instruction.name == "FROM":
            if stage_name is not None:
                stages[stage_name] = (entrypoint, user, shell_cmd)
            args = instruction.args
            base = args[0].lower() if args else ""
            entrypoint, user, shell_cmd = stages.get(
                base, (None, None, _DEFAULT_SHELL)
            )
            stage_name = (
                args[2].lower()
                if len(args) >= 3 and args[1].upper() == "AS"
                else None
            )
        elif instruction.name == "SHELL":
            if instruction.json and instruction.args and instruction.args[0]:
                shell_cmd = tuple(instruction.args)
        elif instruction.name == "ENTRYPOINT":
            if instruction.json:
                entrypoint = (
                    (tuple(instruction.args), False)
                    if instruction.args and instruction.args[0]
                    else None
                )
            else:
                cmd = " ".join(instruction.args).strip()
                entrypoint = ((*shell_cmd, cmd), True) if cmd else None
        elif instruction.name == "USER":
            raw = instruction.args[0].strip() if instruction.args else ""
            raw_user = raw.split(":", 1)[0].strip()
            user = raw_user if raw_user and "$" not in raw_user else None
    if entrypoint is None:
        return None
    return DockerfileEntrypoint(argv=entrypoint[0], shell=entrypoint[1], user=user)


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
    image_prefix_rewrites: Mapping[str, str] | None = None,
    build_url_rewrites: Mapping[str, str] | None = None,
    env: dict[str, str] | None = None,
    build_retries: int = 1,
    retry_delay_s: float = 5.0,
    max_concurrent_builds: int = 4,
    rate_limit_retries: int = 12,
) -> Template:
    """Resolve a Harbor build context or OCI image to a committed AgentENV template."""
    if not api_key or not math.isfinite(timeout) or not 0 < timeout <= 86400:
        raise ValueError(
            "Provide an API key and a build timeout of at most 86400 seconds"
        )
    context = await asyncio.to_thread(_resolve_local_context, source)
    if context is not None:
        digest = await asyncio.to_thread(_context_hash, context)
        label = context.parent.name
    else:
        if not _OCI_IMAGE_RE.fullmatch(source):
            raise ValueError(f"Invalid OCI image reference: {source!r}")
        rewritten_source, matched = _rewrite_image_ref(
            source, _ordered_image_rewrites(image_prefix_rewrites)
        )
        if matched is not None:
            if not _OCI_IMAGE_RE.fullmatch(rewritten_source):
                raise ValueError(
                    f"Invalid rewritten OCI image reference: {rewritten_source!r}"
                )
            source = rewritten_source
        digest = source
        label = source.rsplit("/", 1)[-1]
    flags = list(_terminal_flags) if terminal_only else []
    if cpu is not None:
        flags.extend(["--cpu", str(math.ceil(cpu))])
    if memory is not None:
        flags.extend(["--memory", str(math.ceil(memory * 1024))])
    if context is not None:
        options: list[object] = [digest, True, flags, ubuntu_image, ubuntu_apt_mirror]
        options.append(_BUILD_CURLRC_SCRIPT)
        if env:
            options.append(sorted(env.items()))
            if "APT_MIRROR_ROOT" in env:
                options.append(APT_MIRROR_SCRIPT)
        if image_prefix_rewrites or build_url_rewrites:
            df_text = (await asyncio.to_thread((context / "Dockerfile").read_bytes)).decode("utf-8", "surrogateescape")
            if image_prefix_rewrites:
                _, matched_rewrites = _rewrite_from_prefixes(df_text, image_prefix_rewrites)
                if matched_rewrites:
                    options.append(["image_prefix_rewrites", matched_rewrites])
            if build_url_rewrites:
                _, matched_urls = _rewrite_build_urls(df_text, build_url_rewrites)
                if matched_urls:
                    options.append(["build_url_rewrites", matched_urls])
    else:
        # OCI pull (`aenv pull`) does not use ubuntu_image or ubuntu_apt_mirror.
        options = [digest, False, flags]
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

    async def _run_leader() -> None:
        try:
            async def lookup(name: str) -> Template | None:
                last_exc: BaseException | None = None
                for attempt_idx in range(4):
                    try:
                        return await asyncio.to_thread(
                            _lookup, api_url, api_key, name, timeout
                        )
                    except Exception as exc:
                        if not _is_transient_lookup_error(exc) or attempt_idx >= 3:
                            raise
                        last_exc = exc
                        delay = (2.0**attempt_idx) * random.uniform(0.75, 1.25)
                        _log.warning(
                            "Transient AgentENV lookup error for %s (%s); retrying in %.1fs",
                            name,
                            exc,
                            delay,
                        )
                        await asyncio.sleep(delay)
                assert last_exc is not None
                raise last_exc

            async def delete_zombie(tpl: Template) -> bool:
                return await asyncio.to_thread(
                    _delete_template, api_url, api_key, tpl.id, timeout
                )

            build_sem = _get_build_semaphore(api_url, max_concurrent_builds)
            max_retry_elapsed = max(1.0, min(600.0, timeout * 0.5))
            overall_started = time.monotonic()
            candidate = alias
            template: Template | None = None
            build_try = 0
            rl_try = 0

            while True:
                candidate = alias
                template = await lookup(candidate)
                attempt = 1
                while template is not None and (
                    template.status == "error"
                    or (
                        template.status in {"waiting", "building"}
                        and template.updated_at is not None
                        and (time.time() - template.updated_at) > timeout
                    )
                ):
                    if template.status in {"waiting", "building"}:
                        _log.warning(
                            "Stale AgentENV template %s (%s) stuck in %s for %.0fs; deleting",
                            candidate,
                            template.id,
                            template.status,
                            time.time() - template.updated_at,
                        )
                        if await delete_zombie(template):
                            template = None
                            break
                        _log.warning(
                            "Could not delete stale template %s (%s); advancing to retry alias",
                            candidate,
                            template.id,
                        )
                    attempt += 1
                    candidate = f"{alias}-r{attempt}"
                    template = await lookup(candidate)

                started = time.monotonic()
                if template is None:
                    try:
                        if build_sem is not None:
                            async with build_sem:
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
                                    image_prefix_rewrites,
                                    build_url_rewrites,
                                )
                        else:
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
                                image_prefix_rewrites,
                                build_url_rewrites,
                            )
                    except BuildError as exc:
                        elapsed = time.monotonic() - started
                        total_elapsed = time.monotonic() - overall_started
                        # A different worker may have atomically claimed this exact alias.
                        template = await lookup(candidate)
                        if template is not None and template.status == "ready":
                            break
                        if (
                            template is not None
                            and template.status in {"waiting", "building"}
                            and _is_alias_conflict(exc)
                        ):
                            pass
                        else:
                            if template is not None and template.status in {
                                "waiting",
                                "building",
                            }:
                                _log.warning(
                                    "Cleaning up zombie AgentENV template %s (%s, status=%s) after build failure",
                                    candidate,
                                    template.id,
                                    template.status,
                                )
                                await delete_zombie(template)
                                template = None
                            summary = _error_summary(exc)
                            if _is_rate_limit_error(exc):
                                if (
                                    rl_try >= rate_limit_retries
                                    or total_elapsed >= max_retry_elapsed
                                ):
                                    _log.error(
                                        "AgentENV build for %s rate-limited after %.1fs (%d retries): %s",
                                        candidate,
                                        total_elapsed,
                                        rl_try,
                                        summary,
                                    )
                                    raise
                                rl_try += 1
                                base_delay = (
                                    min(60.0, max(retry_delay_s, 10.0) * (2 ** (rl_try - 1)))
                                    if retry_delay_s > 0
                                    else 0.0
                                )
                                delay = base_delay * random.uniform(0.75, 1.25)
                                _log.warning(
                                    "AgentENV build for %s hit 429 rate limit (retry %d/%d); "
                                    "backing off %.1fs: %s",
                                    candidate,
                                    rl_try,
                                    rate_limit_retries,
                                    delay,
                                    summary,
                                )
                                if delay > 0:
                                    await asyncio.sleep(delay)
                                continue
                            if (
                                _is_non_retryable_build_error(exc)
                                or build_try >= build_retries
                                or elapsed >= max_retry_elapsed
                            ):
                                _log.error(
                                    "AgentENV build for %s failed after %.1fs (attempt %d/%d): %s",
                                    candidate,
                                    elapsed,
                                    build_try + 1,
                                    build_retries + 1,
                                    summary,
                                )
                                raise
                            build_try += 1
                            delay = retry_delay_s * (2 ** (build_try - 1)) if retry_delay_s > 0 else 0.0
                            _log.warning(
                                "AgentENV build for %s failed in %.1fs (attempt %d/%d); "
                                "retrying in %.1fs: %s",
                                candidate,
                                elapsed,
                                build_try,
                                build_retries + 1,
                                delay,
                                summary,
                            )
                            if delay > 0:
                                await asyncio.sleep(delay)
                            continue
                    else:
                        template = await lookup(candidate)

                remaining = max(1.0, timeout - (time.monotonic() - started))
                try:
                    async with asyncio.timeout(remaining):
                        while template is not None and template.status in {
                            "waiting",
                            "building",
                        }:
                            await asyncio.sleep(3)
                            template = await lookup(candidate)
                except TimeoutError:
                    if template is not None and template.status in {"waiting", "building"}:
                        _log.warning(
                            "Timed out waiting %.0fs for AgentENV template %s (%s, status=%s)",
                            remaining,
                            candidate,
                            template.id,
                            template.status,
                        )
                    raise BuildError(
                        f"Timed out after {remaining:.0f}s waiting for AgentENV template {candidate}"
                    ) from None

                if template is not None and template.status == "ready":
                    break
                elapsed = time.monotonic() - started
                if build_try >= build_retries or elapsed >= max_retry_elapsed:
                    break
                build_try += 1
                delay = retry_delay_s * (2 ** (build_try - 1)) if retry_delay_s > 0 else 0.0
                _log.warning(
                    "AgentENV template %s ended with status=%s after %.1fs (attempt %d/%d); "
                    "retrying in %.1fs",
                    candidate,
                    template.status if template is not None else "missing",
                    elapsed,
                    build_try,
                    build_retries + 1,
                    delay,
                )
                if delay > 0:
                    await asyncio.sleep(delay)

            if template is None or template.status != "ready":
                raise BuildError(
                    f"AgentENV alias {candidate} has no ready template "
                    f"(status={template.status if template is not None else 'missing'})"
                )
            _log.info("Ready AgentENV template %s (%s)", candidate, template.id)
            if not future.done():
                future.set_result(template)
        except BaseException as exc:
            if not future.done():
                future.set_exception(exc)
        finally:
            with _guard:
                _pending.pop(key, None)

    # Run leader build in an independent task and shield the waiter so cancelling
    # one caller (e.g. straggler rewind or episode timeout) does not abort or poison
    # sibling callers waiting on the same template alias.
    asyncio.create_task(_run_leader())
    return await asyncio.shield(asyncio.wrap_future(future))
