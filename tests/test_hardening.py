from __future__ import annotations

import asyncio
import os
import signal
import time
from types import SimpleNamespace
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from verifiers.v1.errors import SandboxError

from verifiers_agentenv import runtime, templates


class TemplateHardeningTests(unittest.IsolatedAsyncioTestCase):
    async def test_rate_limit_429_retries_beyond_build_retries(self):
        attempts = 0
        ready = templates.Template("tpl-rl", "ready", 2048)

        def fake_lookup(api_url, api_key, alias, timeout):
            return ready if attempts >= 4 else None

        async def fake_build(*args, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts < 4:
                raise templates.BuildError("HTTP 429: node concurrent build limit reached; retry later")

        with (
            patch.object(templates, "_lookup", side_effect=fake_lookup),
            patch.object(templates, "_build", side_effect=fake_build),
        ):
            res = await templates.ensure_template(
                source="ubuntu:22.04",
                api_url="http://127.0.0.1:28300",
                api_key="test-key",
                aenv=Path("/bin/true"),
                timeout=120,
                build_retries=1,
                retry_delay_s=0.0,
                rate_limit_retries=6,
            )
        self.assertEqual(res, ready)
        self.assertEqual(attempts, 4)

    async def test_build_semaphore_caps_concurrent_builds(self):
        in_flight = 0
        peak = 0
        built: set[str] = set()

        def fake_lookup(api_url, api_key, alias, timeout):
            return templates.Template(alias, "ready", 2048) if alias in built else None

        async def fake_build(context, source, digest, alias, *args, **kwargs):
            nonlocal in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)
            await asyncio.sleep(0.05)
            built.add(alias)
            in_flight -= 1

        with (
            patch.object(templates, "_lookup", side_effect=fake_lookup),
            patch.object(templates, "_build", side_effect=fake_build),
        ):
            tasks = [
                templates.ensure_template(
                    source=f"org/img-{i}:latest",
                    api_url="http://127.0.0.1:28301",
                    api_key="test-key",
                    aenv=Path("/bin/true"),
                    timeout=120,
                    max_concurrent_builds=2,
                )
                for i in range(6)
            ]
            results = await asyncio.gather(*tasks)
        self.assertEqual(len(results), 6)
        self.assertLessEqual(peak, 2)
        self.assertEqual(peak, 2)

    async def test_stale_building_zombie_cleaned_and_fallback_on_delete_failure(self):
        stale = templates.Template("tpl-stale", "building", 0, updated_at=time.time() - 5000)
        ready = templates.Template("tpl-r2", "ready", 2048)
        built_aliases: list[str] = []

        def fake_lookup(api_url, api_key, alias, timeout):
            if alias.endswith("-r2"):
                return ready if alias in built_aliases else None
            return stale

        async def fake_build(context, source, digest, alias, *args, **kwargs):
            built_aliases.append(alias)

        with (
            patch.object(templates, "_lookup", side_effect=fake_lookup),
            patch.object(templates, "_delete_template", return_value=False) as mock_del,
            patch.object(templates, "_build", side_effect=fake_build),
        ):
            res = await templates.ensure_template(
                source="org/stale-img:v1",
                api_url="http://127.0.0.1:28302",
                api_key="test-key",
                aenv=Path("/bin/true"),
                timeout=120,
                retry_delay_s=0.0,
            )
        self.assertEqual(res, ready)
        mock_del.assert_called_once()
        self.assertTrue(built_aliases and built_aliases[0].endswith("-r2"))

    async def test_leader_cancellation_does_not_poison_sibling_waiter(self):
        started = asyncio.Event()
        release = asyncio.Event()
        ready = templates.Template("tpl-shared", "ready", 2048)
        done_build = False

        def fake_lookup(api_url, api_key, alias, timeout):
            return ready if done_build else None

        async def fake_build(*args, **kwargs):
            nonlocal done_build
            started.set()
            await release.wait()
            done_build = True

        kwargs = dict(
            source="org/shared-img:v1",
            api_url="http://127.0.0.1:28303",
            api_key="test-key",
            aenv=Path("/bin/true"),
            timeout=120,
        )
        with (
            patch.object(templates, "_lookup", side_effect=fake_lookup),
            patch.object(templates, "_build", side_effect=fake_build),
        ):
            t1 = asyncio.create_task(templates.ensure_template(**kwargs))
            await started.wait()
            t2 = asyncio.create_task(templates.ensure_template(**kwargs))
            await asyncio.sleep(0.01)
            t1.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await t1
            release.set()
            res = await t2
        self.assertEqual(res, ready)

    async def test_oci_cache_key_ignores_ubuntu_apt_mirror(self):
        aliases: list[str] = []

        def fake_lookup(api_url, api_key, alias, timeout):
            aliases.append(alias)
            return templates.Template("tpl-oci", "ready", 1024)

        with patch.object(templates, "_lookup", side_effect=fake_lookup):
            await templates.ensure_template(
                source="public.ecr.aws/docker/library/python:3.12",
                api_url="http://127.0.0.1:28304",
                api_key="test-key",
                aenv=Path("/bin/true"),
                timeout=60,
                ubuntu_apt_mirror="http://mirrors.aliyun.com/ubuntu",
            )
            await templates.ensure_template(
                source="public.ecr.aws/docker/library/python:3.12",
                api_url="http://127.0.0.1:28304",
                api_key="test-key",
                aenv=Path("/bin/true"),
                timeout=60,
                ubuntu_apt_mirror="http://mirrors.huaweicloud.com/ubuntu",
            )
        self.assertEqual(len(aliases), 2)
        self.assertEqual(aliases[0], aliases[1])

    def test_apt_mirror_sh_rewrites_prior_custom_mirror(self):
        script = Path(templates.__file__).with_name("apt-mirror.sh").read_text()
        # Run awk logic against a synthetic sources.list containing both official & aliyun mirrors
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "sources.list"
            src.write_text(
                "deb http://mirrors.aliyun.com/ubuntu jammy main\n"
                "deb http://security.debian.org/debian-security bookworm-security main\n"
                "deb https://custom.example.com/custom-repo stable main\n"
            )
            test_script = script.replace(
                'for file in /etc/apt/sources.list /etc/apt/sources.list.d/*.list /etc/apt/sources.list.d/*.sources; do',
                f'for file in "{src}"; do',
            ).replace('[ -d /etc/apt ] && [ "$(id -u)" = 0 ]', 'true')
            subprocess.run(
                ["sh", "-c", test_script],
                env={"APT_MIRROR_ROOT": "http://mirrors.huaweicloud.com", "PATH": "/usr/bin:/bin"},
                check=True,
            )
            out = src.read_text()
            self.assertIn("deb http://mirrors.huaweicloud.com/ubuntu jammy main", out)
            self.assertIn("deb http://mirrors.huaweicloud.com/debian-security bookworm-security main", out)
            self.assertIn("deb https://custom.example.com/custom-repo stable main", out)

    async def test_sandbox_create_retries_transient_429_and_wraps_sandbox_error(self):
        cfg = runtime.AgentENVConfig(import_path="verifiers_agentenv.runtime.AgentENVBackend", image="ubuntu:22.04", workdir="/app")
        backend = runtime.AgentENVBackend(cfg)
        fake_sb = MagicMock()
        fake_sb.sandbox_id = "sb-123"
        fake_sb.commands = MagicMock()
        fake_sb.commands.run = AsyncMock(return_value=MagicMock(stdout="/app\n"))
        fake_sb.set_timeout = AsyncMock()

        calls = 0

        async def flaky_create(**kwargs):
            nonlocal calls
            calls += 1
            if calls < 3:
                raise RuntimeError("HTTP 429 Too Many Requests")
            return fake_sb

        with (
            patch.object(runtime.AsyncSandbox, "create", side_effect=flaky_create),
            patch.object(runtime.asyncio, "sleep", new=AsyncMock()),
        ):
            await backend._create("tpl-1", "test-key")
        self.assertEqual(calls, 3)
        self.assertIs(backend._sandbox, fake_sb)
        await backend._stop_lease()

        # Non-transient failure wraps into SandboxError
        backend2 = runtime.AgentENVBackend(cfg)
        with patch.object(runtime.AsyncSandbox, "create", side_effect=RuntimeError("HTTP 400 bad template")):
            with self.assertRaises(SandboxError):
                await backend2._create("tpl-bad", "test-key")


def test_run_boot_command_retries_read_timeout_and_wraps_sandbox_error():
    import asyncio
    from types import SimpleNamespace
    import httpx
    from verifiers.v1.errors import SandboxError
    from verifiers_agentenv.runtime import AgentENVBackend, AgentENVConfig

    cfg = AgentENVConfig(
        import_path="verifiers_agentenv.runtime.AgentENVBackend",
        image="ubuntu:22.04",
        api_url="http://127.0.0.1:28300",
    )
    backend = AgentENVBackend(cfg, name="boot-retry-test")
    calls = {"n": 0}

    class _FakeCommands:
        async def run(self, cmd, user="root", timeout=30, request_timeout=30):
            calls["n"] += 1
            if calls["n"] < 3:
                raise httpx.ReadTimeout("simulated envd cold-boot stall")
            return SimpleNamespace(stdout="/app\n", stderr="", exit_code=0)

    backend._sandbox = SimpleNamespace(sandbox_id="sb-1", commands=_FakeCommands())
    backend.info.id = "sb-1"

    res = asyncio.run(backend._run_boot_command("pwd -P", label="pwd", timeout=30))
    assert res.stdout == "/app\n"
    assert calls["n"] == 3

    # Permanent timeout wraps into SandboxError instead of leaking raw ReadTimeout
    class _AlwaysTimeout:
        async def run(self, cmd, user="root", timeout=30, request_timeout=30):
            raise httpx.ReadTimeout("always stalled")

    backend._sandbox = SimpleNamespace(sandbox_id="sb-2", commands=_AlwaysTimeout())
    backend.info.id = "sb-2"
    try:
        asyncio.run(backend._run_boot_command("pwd -P", label="pwd", timeout=30, attempts=2))
        raise AssertionError("expected SandboxError")
    except SandboxError as exc:
        assert "ReadTimeout" in str(exc)


def test_power_guard_script_is_valid_posix_sh_and_blocks_reboot(tmp_path):
    import subprocess
    from verifiers_agentenv.runtime import POWER_GUARD_SCRIPT

    chk = subprocess.run(["sh", "-n", "-c", POWER_GUARD_SCRIPT], capture_output=True, text=True)
    assert chk.returncode == 0, chk.stderr

    fake_dir = tmp_path / "sbin"
    fake_dir.mkdir()
    fake_reboot = fake_dir / "reboot"
    fake_reboot.write_text("#!/bin/sh\necho real\n")
    fake_reboot.chmod(0o755)
    script = POWER_GUARD_SCRIPT.replace("/sbin /usr/sbin /bin /usr/bin", str(fake_dir))
    res = subprocess.run(["sh", "-c", script], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    run_reboot = subprocess.run([str(fake_reboot)], capture_output=True, text=True)
    assert run_reboot.returncode == 1
    assert "Operation not permitted" in run_reboot.stderr


def test_boot_init_redirects_apt_mirror_mktemp_to_var_tmp(tmp_path):
    import asyncio
    from unittest.mock import AsyncMock, MagicMock, patch
    from verifiers_agentenv import runtime

    cfg = runtime.AgentENVConfig(
        import_path="verifiers_agentenv.runtime.AgentENVBackend",
        image="ubuntu:24.04",
        workdir="/app",
        env={"APT_MIRROR_ROOT": "http://mirrors.huaweicloud.com"},
    )
    backend = runtime.AgentENVBackend(cfg, name="boot-tmpdir-test")
    captured_cmds = []

    async def fake_run(cmd, user="root", timeout=60, request_timeout=60):
        captured_cmds.append(cmd)
        return MagicMock(stdout="", stderr="", exit_code=0)

    fake_sb = MagicMock()
    fake_sb.sandbox_id = "sb-tmpdir"
    fake_sb.commands = MagicMock()
    fake_sb.commands.run = AsyncMock(side_effect=fake_run)
    fake_sb.set_timeout = AsyncMock()

    async def _go():
        with patch.object(runtime.AsyncSandbox, "create", new=AsyncMock(return_value=fake_sb)):
            await backend._create("tpl-1", "test-key")
        await backend._stop_lease()

    asyncio.run(_go())
    assert len(captured_cmds) == 1
    cmd = captured_cmds[0]
    assert "export TMPDIR=/var/tmp" in cmd
    assert cmd.index("export TMPDIR=/var/tmp") < cmd.index("tmp=$(mktemp)")


def test_image_prefix_rewrites_rocker_and_preserves_unmatched_hash(tmp_path):
    import asyncio
    from unittest.mock import patch
    from verifiers_agentenv import templates

    df_rocker = tmp_path / "rocker" / "Dockerfile"
    df_rocker.parent.mkdir()
    df_rocker.write_text("FROM rocker/r-ver:4.4.0\nRUN echo hi\n")
    templates._configure_dockerfile(
        df_rocker,
        image=None,
        apt_mirror=None,
        image_prefix_rewrites={"rocker/": "ghcr.io/rocker-org/"},
    )
    assert df_rocker.read_text().startswith("FROM ghcr.io/rocker-org/r-ver:4.4.0\n")

    ctx_u = tmp_path / "ubuntu_task" / "environment"
    ctx_u.mkdir(parents=True)
    (ctx_u / "Dockerfile").write_text("FROM ubuntu:24.04\nRUN echo ok\n")

    aliases = []
    def fake_lookup(api_url, api_key, name, timeout):
        aliases.append(name)
        return templates.Template(id="t1", status="ready", disk_mb=10240)

    async def _go():
        with patch.object(templates, "_lookup", side_effect=fake_lookup):
            await templates.ensure_template(
                source=ctx_u.as_uri(),
                api_url="http://127.0.0.1:28300",
                api_key="k",
                aenv=Path("/bin/true"),
                timeout=60,
            )
            templates._pending.clear()
            await templates.ensure_template(
                source=ctx_u.as_uri(),
                api_url="http://127.0.0.1:28300",
                api_key="k",
                aenv=Path("/bin/true"),
                timeout=60,
                image_prefix_rewrites={"rocker/": "ghcr.io/rocker-org/"},
            )
    asyncio.run(_go())
    assert len(aliases) == 2
    assert aliases[0] == aliases[1], "Unmatched Dockerfile hash must NOT change!"


def test_error_summary_surfaces_buildkit_root_cause_and_non_retryable():
    from verifiers_agentenv.templates import BuildError, _error_summary, _is_non_retryable_build_error

    exc = BuildError(
        "AgentENV build for seta-boston exited 1\n"
        "#2 [internal] load metadata for docker.io/rocker/r-ver:4.4.0\n"
        "#2 ERROR: unexpected status from HEAD request: 403 Forbidden\n"
        "denied: this image is not in the allowlist.\n"
        "Connection reset without closing handshake"
    )
    summary = _error_summary(exc)
    assert "403 Forbidden" in summary
    assert _is_non_retryable_build_error(exc)


class ProcessStartTimeoutTests(unittest.IsolatedAsyncioTestCase):
    async def test_process_start_timeout_propagates_and_closes_stream(self) -> None:
        """process_start_timeout forwards to request_timeout and start-event wait, and closes stream."""
        import httpcore
        from pydantic import ValidationError

        self.assertEqual(runtime.AgentENVConfig(import_path="verifiers_agentenv.runtime.AgentENVBackend").process_start_timeout, 60)
        with self.assertRaises(ValidationError):
            runtime.AgentENVConfig(import_path="verifiers_agentenv.runtime.AgentENVBackend", process_start_timeout=0)

        for mode in ("asyncio_timeout", "httpcore_timeout"):
            recorded: dict = {"closed": False, "request_timeout": None}

            async def _hanging_events(cur_mode: str = mode, rec: dict = recorded):
                try:
                    if cur_mode == "httpcore_timeout":
                        raise httpcore.ConnectTimeout("connect timed out")
                    await asyncio.sleep(5)
                    yield None
                finally:
                    rec["closed"] = True

            class _FakeConnConfig:
                def get_request_timeout(self, request_timeout=None):
                    return request_timeout if request_timeout is not None else 30

            class _FakeRpc:
                def astart(self, request, *, headers, timeout, request_timeout):
                    del request, headers, timeout
                    recorded["request_timeout"] = request_timeout
                    return _hanging_events()

            class _FakeCommands:
                _envd_version = "0.2.0"
                _connection_config = _FakeConnConfig()
                _rpc = _FakeRpc()

            class _FakeSandbox:
                commands = _FakeCommands()

            class _FakeRuntime:
                user = "root"

                def process_env(self, env):
                    return dict(env)

            cfg = runtime.AgentENVConfig(import_path="verifiers_agentenv.runtime.AgentENVBackend", process_start_timeout=0.05)
            backend = runtime.AgentENVBackend(cfg)
            backend._sandbox = _FakeSandbox()  # type: ignore[assignment]

            with self.assertRaisesRegex(SandboxError, "after 0.05s"):
                await backend.exec(_FakeRuntime(), ["echo", "hi"], {})  # type: ignore[arg-type]

            self.assertAlmostEqual(recorded["request_timeout"], 0.05)
            self.assertTrue(recorded["closed"])


def test_rewrite_build_urls_single_pass_boundaries_and_cache_hash(tmp_path: Path):
    import pytest
    from pydantic import ValidationError
    from verifiers_agentenv.templates import _configure_dockerfile, _rewrite_build_urls

    # Longest-prefix-first + single-pass (no chaining) + left/right boundaries + comment skip
    rewrites = {
        "https://cloud.r-project.org": "https://mirrors.tuna.tsinghua.edu.cn/CRAN",
        "https://cloud.r-project.org/bin": "https://fast.example/r-bin",
        "https://a.example": "https://b.example",
        "https://b.example": "https://c.example",
    }
    df_in = (
        "FROM r-base:4.4.0\n"
        "# Reference https://cloud.r-project.org must stay untouched in comments\n"
        r'RUN Rscript -e "install.packages(\"data.table\", repos=\"https://cloud.r-project.org\")"' + "\n"
        "RUN Rscript -e 'install.packages(\"zoo\", repos=\"https://cloud.r-project.org/\")'\n"
        "RUN curl -fsSL https://cloud.r-project.org/bin/linux && echo ${R:-https://cloud.r-project.org}\n"
        "RUN echo `https://cloud.r-project.org` https://cloud.r-project.org>/tmp/u [https://cloud.r-project.org]\n"
        "RUN curl -fsSL https://gh-proxy.com/https://cloud.r-project.org/src\n"
        "RUN echo https://cloud.r-project.org.evil.com https://cloud.r-project.org:8443 https://cloud.r-project.org-alt\n"
        "RUN echo https://a.example/pkg https://b.example/pkg\n"
    )
    out, matched = _rewrite_build_urls(df_in, rewrites)
    assert "# Reference https://cloud.r-project.org must stay untouched in comments" in out
    assert r'repos=\"https://mirrors.tuna.tsinghua.edu.cn/CRAN\"' in out
    assert 'repos="https://mirrors.tuna.tsinghua.edu.cn/CRAN/"' in out
    assert "https://fast.example/r-bin/linux" in out
    assert "${R:-https://mirrors.tuna.tsinghua.edu.cn/CRAN}" in out
    assert "`https://mirrors.tuna.tsinghua.edu.cn/CRAN`" in out
    assert "https://mirrors.tuna.tsinghua.edu.cn/CRAN>/tmp/u" in out
    assert "[https://mirrors.tuna.tsinghua.edu.cn/CRAN]" in out
    assert "https://gh-proxy.com/https://cloud.r-project.org/src" in out
    assert "https://cloud.r-project.org.evil.com" in out
    assert "https://cloud.r-project.org:8443" in out
    assert "https://cloud.r-project.org-alt" in out
    assert "https://b.example/pkg https://c.example/pkg" in out
    assert ("https://cloud.r-project.org", "https://mirrors.tuna.tsinghua.edu.cn/CRAN") in matched
    assert ("https://cloud.r-project.org/bin", "https://fast.example/r-bin") in matched

    # Shared validation rejects malformed, quote-injecting, and conflicting entries in BOTH builder & Pydantic
    for bad in (
        {"ftp://bad.example": "https://ok.example"},
        {"https://ok.example": 'https://x.example"inject'},
        {"https://ok.example": "https://x.example;rm -rf /"},
        {"https://dup.example": "https://x.example", "https://dup.example/": "https://y.example"},
    ):
        with pytest.raises(ValueError):
            _rewrite_build_urls("RUN echo hi", bad)
        with pytest.raises(ValidationError):
            runtime.AgentENVConfig(
                import_path="verifiers_agentenv.runtime.AgentENVBackend",
                build_url_rewrites=bad,
            )

    # _configure_dockerfile applies build_url_rewrites and injects apt-mirror before exec-form apk/microdnf
    df_path = tmp_path / "Dockerfile"
    df_path.write_text(
        'FROM alpine:3.19\nRUN ["apk", "add", "--no-cache", "curl"]\n'
        'RUN echo https://cloud.r-project.org/src\n',
        encoding="utf-8",
    )
    _configure_dockerfile(
        df_path,
        None,
        None,
        {"APT_MIRROR_ROOT": "http://mirrors.huaweicloud.com"},
        build_url_rewrites={"https://cloud.r-project.org": "https://mirrors.tuna.tsinghua.edu.cn/CRAN"},
    )
    configured = df_path.read_text(encoding="utf-8")
    assert "https://mirrors.tuna.tsinghua.edu.cn/CRAN/src" in configured
    assert configured.index("APT_MIRROR_ROOT") < configured.index("/etc/apk/repositories")
    assert configured.index("/etc/apk/repositories") < configured.index('RUN ["apk"')

    # Cache hash invariance for unmatched & comment-only Dockerfiles, hash change for real matches
    ctx_plain = tmp_path / "ctx_plain"
    ctx_plain.mkdir()
    (ctx_plain / "Dockerfile").write_text(
        "FROM ubuntu:24.04\n# see https://cloud.r-project.org\nRUN echo ok\n"
    )
    ctx_r = tmp_path / "ctx_r"
    ctx_r.mkdir()
    (ctx_r / "Dockerfile").write_text("FROM r-base:4.4.0\nRUN echo https://cloud.r-project.org\n")

    aliases = []

    def fake_lookup(api_url, api_key, name, timeout):
        aliases.append(name)
        return templates.Template(id="t1", status="ready", disk_mb=10240)

    async def _go():
        with patch.object(templates, "_lookup", side_effect=fake_lookup):
            for ctx, rw in (
                (ctx_plain, None),
                (ctx_plain, {"https://cloud.r-project.org": "https://mirrors.tuna.tsinghua.edu.cn/CRAN"}),
                (ctx_r, None),
                (ctx_r, {"https://cloud.r-project.org": "https://mirrors.tuna.tsinghua.edu.cn/CRAN"}),
            ):
                templates._pending.clear()
                await templates.ensure_template(
                    source=ctx.as_uri(),
                    api_url="http://127.0.0.1:28300",
                    api_key="k",
                    aenv=Path("/bin/true"),
                    timeout=60,
                    build_url_rewrites=rw,
                )

    asyncio.run(_go())
    assert aliases[0] == aliases[1], "Comment-only / unmatched Dockerfile hash must NOT change!"
    assert aliases[2] != aliases[3], "Matched Dockerfile hash MUST include build_url_rewrites!"


def test_apt_mirror_script_alpine_alma_rocky_and_missing_awk(tmp_path: Path):
    import os
    import shutil
    import subprocess

    script_text = templates.APT_MIRROR_SCRIPT
    fake_etc = tmp_path / "etc"
    (fake_etc / "apk").mkdir(parents=True)
    (fake_etc / "yum.repos.d").mkdir(parents=True)

    apk_repo = fake_etc / "apk" / "repositories"
    apk_repo.write_text(
        "# comment https://dl-cdn.alpinelinux.org/alpine/v3.19/main\n"
        "https://dl-cdn.alpinelinux.org/alpine/v3.19/main\n"
        "http://dl-cdn.alpinelinux.org/alpine/v3.19/community\n"
        "@edge https://dl-cdn.alpinelinux.org/alpine/edge/testing\n"
        "https://custom.example/alpine/v3.19/main\n",
        encoding="utf-8",
    )
    alma_repo = fake_etc / "yum.repos.d" / "almalinux-baseos.repo"
    alma_repo.write_text(
        "[baseos]\n"
        "mirrorlist = https://mirrors.almalinux.org/mirrorlist/$releasever/baseos\n"
        "# baseurl = https://repo.almalinux.org/almalinux/$releasever/BaseOS/$basearch/os/\n"
        "baseurl=http://repo.almalinux.org/almalinux/$releasever/AppStream/$basearch/os/\n",
        encoding="utf-8",
    )
    rocky9_repo = fake_etc / "yum.repos.d" / "rocky.repo"
    rocky9_repo.write_text(
        "[baseos]\n"
        "mirrorlist=https://mirrors.rockylinux.org/mirrorlist?arch=$basearch&repo=BaseOS-$releasever$rltype\n"
        "#baseurl=http://dl.rockylinux.org/$contentdir/$releasever/BaseOS/$basearch/os/\n",
        encoding="utf-8",
    )
    rocky8_repo = fake_etc / "yum.repos.d" / "Rocky-BaseOS.repo"
    rocky8_repo.write_text(
        "[baseos]\n"
        "mirrorlist=https://mirrors.rockylinux.org/mirrorlist?arch=$basearch&repo=BaseOS-$releasever\n"
        "#baseurl=https://dl.rockylinux.org/pub/rocky/8/BaseOS/$basearch/os/\n",
        encoding="utf-8",
    )
    other_repo = fake_etc / "yum.repos.d" / "epel.repo"
    other_repo.write_text(
        "[epel]\nmirrorlist=https://mirrors.fedoraproject.org/metalink?repo=epel-9\n",
        encoding="utf-8",
    )

    test_script = script_text.replace("/etc/", f"{fake_etc}/").replace('[ "$(id -u)" = 0 ]', "true")
    env = {**os.environ, "APT_MIRROR_ROOT": "http://mirrors.huaweicloud.com/"}
    for _ in range(2):
        res = subprocess.run(["sh", "-ec", test_script], env=env, capture_output=True, text=True)
        assert res.returncode == 0, res.stderr

    assert apk_repo.read_text(encoding="utf-8") == (
        "# comment https://dl-cdn.alpinelinux.org/alpine/v3.19/main\n"
        "http://mirrors.huaweicloud.com/alpine/v3.19/main\n"
        "http://mirrors.huaweicloud.com/alpine/v3.19/community\n"
        "@edge http://mirrors.huaweicloud.com/alpine/edge/testing\n"
        "https://custom.example/alpine/v3.19/main\n"
    )
    assert alma_repo.read_text(encoding="utf-8") == (
        "[baseos]\n"
        "#mirrorlist = https://mirrors.almalinux.org/mirrorlist/$releasever/baseos\n"
        "baseurl=http://mirrors.huaweicloud.com/almalinux/$releasever/BaseOS/$basearch/os/\n"
        "baseurl=http://mirrors.huaweicloud.com/almalinux/$releasever/AppStream/$basearch/os/\n"
    )
    assert rocky9_repo.read_text(encoding="utf-8") == (
        "[baseos]\n"
        "#mirrorlist=https://mirrors.rockylinux.org/mirrorlist?arch=$basearch&repo=BaseOS-$releasever$rltype\n"
        "baseurl=http://mirrors.huaweicloud.com/rockylinux/$releasever/BaseOS/$basearch/os/\n"
    )
    assert rocky8_repo.read_text(encoding="utf-8") == (
        "[baseos]\n"
        "#mirrorlist=https://mirrors.rockylinux.org/mirrorlist?arch=$basearch&repo=BaseOS-$releasever\n"
        "baseurl=http://mirrors.huaweicloud.com/rockylinux/8/BaseOS/$basearch/os/\n"
    )
    assert other_repo.read_text(encoding="utf-8") == (
        "[epel]\nmirrorlist=https://mirrors.fedoraproject.org/metalink?repo=epel-9\n"
    )

    # Minimal container without awk must exit 0 gracefully (never rc=127)
    no_awk_bin = tmp_path / "no_awk_bin"
    no_awk_bin.mkdir()
    sh_bin = shutil.which("sh")
    assert sh_bin is not None
    res_no_awk = subprocess.run(
        [sh_bin, "-ec", test_script],
        env={"PATH": str(no_awk_bin), "APT_MIRROR_ROOT": "http://mirrors.huaweicloud.com"},
        capture_output=True,
        text=True,
    )
    assert res_no_awk.returncode == 0, res_no_awk.stderr


class EntrypointBootTests(unittest.IsolatedAsyncioTestCase):
    def test_parse_dockerfile_entrypoint_variants(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            df = root / "Dockerfile"

            # Exec form + USER with :group
            df.write_text(
                "FROM ubuntu:24.04\n"
                "USER appuser:appgroup\n"
                r'ENTRYPOINT ["/bin/bash", "-c", "bash /opt/start.sh && exec \"$@\"", "--"]' + "\n"
                'CMD ["/bin/bash"]\n'
            )
            ep = templates.parse_dockerfile_entrypoint(root.as_uri())
            self.assertEqual(
                ep,
                templates.DockerfileEntrypoint(
                    argv=("/bin/bash", "-c", 'bash /opt/start.sh && exec "$@"', "--"),
                    shell=False,
                    user="appuser",
                ),
            )

            # Shell form with default SHELL
            df.write_text("FROM ubuntu:24.04\nENTRYPOINT /entrypoint.sh --flag\n")
            ep = templates.parse_dockerfile_entrypoint(root.as_uri())
            self.assertEqual(
                ep,
                templates.DockerfileEntrypoint(
                    argv=("/bin/sh", "-c", "/entrypoint.sh --flag"),
                    shell=True,
                    user=None,
                ),
            )

            # SHELL instruction changes shell-form ENTRYPOINT and inherits across stages
            df.write_text(
                "FROM --platform=linux/amd64 ubuntu:24.04 AS base\n"
                'SHELL ["/bin/bash", "-lc"]\n'
                "FROM base\n"
                "ENTRYPOINT /entrypoint.sh --flag\n"
            )
            ep = templates.parse_dockerfile_entrypoint(root.as_uri())
            self.assertEqual(
                ep,
                templates.DockerfileEntrypoint(
                    argv=("/bin/bash", "-lc", "/entrypoint.sh --flag"),
                    shell=True,
                    user=None,
                ),
            )

            # Reset with ENTRYPOINT [] and empty ENTRYPOINT [""]
            for reset_line in ("ENTRYPOINT []", 'ENTRYPOINT [""]'):
                df.write_text(
                    "FROM ubuntu:24.04\n"
                    'ENTRYPOINT ["/entrypoint.sh"]\n'
                    f"{reset_line}\n"
                )
                self.assertIsNone(templates.parse_dockerfile_entrypoint(root.as_uri()))

            # Multi-stage: internal stage inherits ENTRYPOINT + USER; external FROM resets
            df.write_text(
                "FROM ubuntu:24.04 AS base\n"
                "USER svc\n"
                'ENTRYPOINT ["/base.sh"]\n'
                "FROM --platform=linux/amd64 base AS derived\n"
                "RUN echo ok\n"
            )
            self.assertEqual(
                templates.parse_dockerfile_entrypoint(root.as_uri()),
                templates.DockerfileEntrypoint(argv=("/base.sh",), shell=False, user="svc"),
            )

            df.write_text(
                "FROM ubuntu:24.04 AS builder\n"
                'ENTRYPOINT ["/builder.sh"]\n'
                "FROM ubuntu:24.04\n"
                'CMD ["sleep", "infinity"]\n'
            )
            self.assertIsNone(templates.parse_dockerfile_entrypoint(root.as_uri()))

            # Unresolved $VAR USER falls back to None (root)
            df.write_text(
                "FROM ubuntu:24.04\n"
                "USER $APP_USER\n"
                'ENTRYPOINT ["/entrypoint.sh"]\n'
            )
            ep = templates.parse_dockerfile_entrypoint(root.as_uri())
            self.assertIsNotNone(ep)
            self.assertIsNone(ep.user)

            # Non-file OCI image returns None
            self.assertIsNone(templates.parse_dockerfile_entrypoint("ubuntu:24.04"))

    def test_entrypoint_boot_script_real_shell_patterns(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ep_tmp = root / "ep_tmp"
            ep_tmp.mkdir()
            pgids_to_kill: list[int] = []
            try:
                # 1) exec "$@" pattern -> instant ready via sentinel, isolated tmp_dir, zero stale files
                marker1 = root / "marker1.txt"
                pgid1 = root / "pgid1.txt"
                bg1 = root / "bg1.pid"
                ep1 = root / "ep_exec_args.sh"
                ep1.write_text(
                    "#!/bin/sh\n"
                    f"echo $$ > {pgid1}\n"
                    f"sleep 60 </dev/null >/dev/null 2>&1 & echo $! > {bg1}\n"
                    f"echo started > {marker1}\n"
                    'exec "$@"\n'
                )
                ep1.chmod(0o755)
                script1 = runtime._build_entrypoint_boot_script(
                    templates.DockerfileEntrypoint(argv=(str(ep1),), shell=False),
                    ready_timeout_s=5.0,
                    tmp_dir=str(ep_tmp),
                )
                t0 = time.monotonic()
                res1 = subprocess.run(["/bin/sh", "-c", script1], capture_output=True, text=True, timeout=10)
                dt1 = time.monotonic() - t0
                self.assertEqual(res1.returncode, 0, res1.stderr)
                self.assertLess(dt1, 2.0, f"exec $@ took {dt1:.2f}s")
                self.assertEqual(marker1.read_text().strip(), "started")
                pgids_to_kill.append(int(pgid1.read_text().strip()))
                os.kill(int(bg1.read_text().strip()), 0)
                self.assertEqual(list(ep_tmp.glob(".vf-entrypoint-ready-*")), [])

                # 2) exec tail -f /dev/null pattern (like nl2bash__062) -> fast ready via /proc/comm
                marker2 = root / "marker2.txt"
                pgid2 = root / "pgid2.txt"
                bg2 = root / "bg2.pid"
                ep2 = root / "ep_tail.sh"
                ep2.write_text(
                    "#!/bin/sh\n"
                    f"echo $$ > {pgid2}\n"
                    f"sleep 60 </dev/null >/dev/null 2>&1 & echo $! > {bg2}\n"
                    f"echo tail_ready > {marker2}\n"
                    "exec tail -f /dev/null\n"
                )
                ep2.chmod(0o755)
                script2 = runtime._build_entrypoint_boot_script(
                    templates.DockerfileEntrypoint(argv=(str(ep2),), shell=False),
                    ready_timeout_s=5.0,
                    tmp_dir=str(ep_tmp),
                )
                t0 = time.monotonic()
                res2 = subprocess.run(["/bin/sh", "-c", script2], capture_output=True, text=True, timeout=10)
                dt2 = time.monotonic() - t0
                self.assertEqual(res2.returncode, 0, res2.stderr)
                self.assertLess(dt2, 2.0, f"exec tail took {dt2:.2f}s")
                self.assertEqual(marker2.read_text().strip(), "tail_ready")
                pgids_to_kill.append(int(pgid2.read_text().strip()))
                os.kill(int(bg2.read_text().strip()), 0)

                # 3) One-shot script exiting non-zero -> reports vf-entrypoint-exited:7
                ep3 = root / "ep_fail.sh"
                ep3.write_text("#!/bin/sh\nexit 7\n")
                ep3.chmod(0o755)
                script3 = runtime._build_entrypoint_boot_script(
                    templates.DockerfileEntrypoint(argv=(str(ep3),), shell=False),
                    ready_timeout_s=5.0,
                    tmp_dir=str(ep_tmp),
                )
                res3 = subprocess.run(["/bin/sh", "-c", script3], capture_output=True, text=True, timeout=10)
                self.assertEqual(res3.returncode, 0)
                self.assertIn("vf-entrypoint-exited:7", res3.stdout)

                # 4) Integer-only sleep fallback steps by +5 (not +1) and unwritable tmp_dir falls back cleanly
                fake_bin = root / "fake_bin"
                fake_bin.mkdir()
                fake_sleep = fake_bin / "sleep"
                fake_sleep.write_text(
                    "#!/bin/sh\n"
                    'case "$1" in *.*) exit 1 ;; esac\n'
                    "exec /bin/sleep 0.05\n"
                )
                fake_sleep.chmod(0o755)
                ep4 = root / "ep_slow.sh"
                pgid4 = root / "pgid4.txt"
                ep4.write_text(f"#!/bin/sh\necho $$ > {pgid4}\n/bin/sleep 30\n")
                ep4.chmod(0o755)
                script4 = runtime._build_entrypoint_boot_script(
                    templates.DockerfileEntrypoint(argv=(str(ep4),), shell=False),
                    ready_timeout_s=1.0,
                    tmp_dir=str(root / "missing_unwritable"),
                )
                env4 = {**os.environ, "PATH": f"{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}"}
                t0 = time.monotonic()
                res4 = subprocess.run(["/bin/sh", "-c", script4], env=env4, capture_output=True, text=True, timeout=5)
                self.assertEqual(res4.returncode, 0, res4.stderr)
                # polls = 5 -> with +5 step, integer fallback executes only 1 iteration (~0.05s)
                self.assertLess(time.monotonic() - t0, 1.0)
                if pgid4.is_file():
                    pgids_to_kill.append(int(pgid4.read_text().strip()))
            finally:
                for pgid in pgids_to_kill:
                    try:
                        os.killpg(pgid, signal.SIGTERM)
                    except OSError:
                        pass

    async def test_start_runs_entrypoint_outside_shield_and_preserves_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Dockerfile").write_text(
                "FROM ubuntu:24.04\n"
                "USER appuser\n"
                'ENTRYPOINT ["/entrypoint.sh"]\n'
            )

            def make_fake_process(stdout: bytes = b"", stderr: bytes = b"", rc: int = 0, block: bool = False):
                async def _iter(data: bytes):
                    if block:
                        await asyncio.Event().wait()
                    if data:
                        yield data

                proc = MagicMock()
                proc.stdout = _iter(stdout)
                proc.stderr = _iter(stderr)
                if block:
                    async def _block_wait():
                        await asyncio.Event().wait()
                    proc.wait = _block_wait
                else:
                    proc.wait = AsyncMock(return_value=rc)
                proc.kill = AsyncMock()
                return proc

            async def run_start(terminal_only: bool, proc=None, exec_side_effect=None):
                cfg = runtime.AgentENVConfig(
                    import_path="verifiers_agentenv.runtime.AgentENVBackend",
                    image=root.as_uri(),
                    terminal_only=terminal_only,
                    workdir="/app",
                )
                backend = runtime.AgentENVBackend(cfg)
                backend.env = {"TASK_TOKEN": "keep-me"}
                fake_sb = MagicMock()
                fake_sb.sandbox_id = "sb-ep"
                fake_sb.commands = MagicMock()
                fake_sb.commands.run = AsyncMock(return_value=MagicMock(stdout="", stderr="", exit_code=0))
                fake_sb.set_timeout = AsyncMock()
                tpl = templates.Template(id="tpl-ep", status="ready", disk_mb=20480)
                recorded = []

                async def fake_exec(rt, argv, env):
                    recorded.append((rt, argv, env))
                    if exec_side_effect is not None:
                        raise exec_side_effect
                    return proc or make_fake_process()

                with (
                    patch.dict(os.environ, {"E2B_API_KEY": "k"}),
                    patch.object(runtime, "ensure_template", new=AsyncMock(return_value=tpl)),
                    patch.object(runtime.AsyncSandbox, "create", new=AsyncMock(return_value=fake_sb)),
                    patch.object(backend, "exec", side_effect=fake_exec),
                ):
                    await backend.start()
                await backend._stop_lease()
                return recorded

            # terminal_only=True -> preserves backend.env and runs as Dockerfile USER
            rec_on = await run_start(terminal_only=True)
            self.assertEqual(len(rec_on), 1)
            rt_arg, argv_arg, _ = rec_on[0]
            self.assertEqual(rt_arg.user, "appuser")
            self.assertEqual(rt_arg.process_env({}), {"TASK_TOKEN": "keep-me"})
            self.assertIn("/entrypoint.sh", argv_arg[-1])

            # terminal_only=False -> build snapshot owns startup, do not run twice
            rec_off = await run_start(terminal_only=False)
            self.assertEqual(len(rec_off), 0)

            # Non-zero entrypoint exit logs warning without raising SandboxError
            with self.assertLogs(runtime.logger, level="WARNING") as cm:
                await run_start(terminal_only=True, proc=make_fake_process(stdout=b"vf-entrypoint-exited:1\n"))
            self.assertTrue(any("exited 1" in msg for msg in cm.output))

            # envd exec() failure (e.g. process_start_timeout) propagates SandboxError loudly
            with self.assertRaisesRegex(SandboxError, "process start event"):
                await run_start(
                    terminal_only=True,
                    exec_side_effect=SandboxError("AgentENV timed out waiting for process start event after 60s"),
                )

            # Cancellation during _start_entrypoint is NOT pinned by run_shielded and kills launcher process
            blocked = make_fake_process(block=True)
            started_ev = asyncio.Event()

            async def _cancel_test():
                cfg = runtime.AgentENVConfig(
                    import_path="verifiers_agentenv.runtime.AgentENVBackend",
                    image=root.as_uri(),
                    terminal_only=True,
                    workdir="/app",
                )
                backend = runtime.AgentENVBackend(cfg)
                fake_sb = MagicMock()
                fake_sb.sandbox_id = "sb-cancel"
                fake_sb.commands = MagicMock()
                fake_sb.commands.run = AsyncMock(return_value=MagicMock(stdout="", stderr="", exit_code=0))
                fake_sb.set_timeout = AsyncMock()
                tpl = templates.Template(id="tpl-ep", status="ready", disk_mb=20480)

                async def blocking_exec(rt, argv, env):
                    started_ev.set()
                    return blocked

                with (
                    patch.dict(os.environ, {"E2B_API_KEY": "k"}),
                    patch.object(runtime, "ensure_template", new=AsyncMock(return_value=tpl)),
                    patch.object(runtime.AsyncSandbox, "create", new=AsyncMock(return_value=fake_sb)),
                    patch.object(backend, "exec", side_effect=blocking_exec),
                ):
                    task = asyncio.create_task(backend.start())
                    await started_ev.wait()
                    await asyncio.sleep(0.02)
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await asyncio.wait_for(task, timeout=1.0)
                await backend._stop_lease()

            await _cancel_test()
            blocked.kill.assert_awaited_once()


class OciImagePrefixRewriteTests(unittest.IsolatedAsyncioTestCase):
    async def test_ensure_template_rewrites_oci_source_and_changes_alias(self):
        pulled_sources: list[str] = []
        aliases: list[str] = []

        async def fake_build(context, source, digest, alias, *args, **kwargs):
            pulled_sources.append(source)
            aliases.append(alias)

        ready = templates.Template(id="tpl-oci", status="ready", disk_mb=20480)
        lookup_calls = 0

        def fake_lookup(api_url, api_key, alias, timeout):
            nonlocal lookup_calls
            lookup_calls += 1
            return None if lookup_calls % 2 == 1 else ready

        with (
            patch.object(templates, "_lookup", side_effect=fake_lookup),
            patch.object(templates, "_build", side_effect=fake_build),
        ):
            await templates.ensure_template(
                source="alexgshaw/adaptive-rejection-sampler:20251031",
                api_url="http://127.0.0.1:28300",
                api_key="k",
                aenv=Path("/bin/true"),
                timeout=60.0,
                image_prefix_rewrites={"alexgshaw/": "docker.1ms.run/alexgshaw/"},
            )
            await templates.ensure_template(
                source="docker.io/alexgshaw/adaptive-rejection-sampler:20251031",
                api_url="http://127.0.0.1:28300",
                api_key="k",
                aenv=Path("/bin/true"),
                timeout=60.0,
                image_prefix_rewrites={"docker.io/alexgshaw/": "docker.1ms.run/alexgshaw/"},
            )
            await templates.ensure_template(
                source="docker.1ms.run/alexgshaw/adaptive-rejection-sampler:20251031",
                api_url="http://127.0.0.1:28300",
                api_key="k",
                aenv=Path("/bin/true"),
                timeout=60.0,
                image_prefix_rewrites={"alexgshaw/": "docker.1ms.run/alexgshaw/"},
            )
            await templates.ensure_template(
                source="alexgshaw/adaptive-rejection-sampler:20251031",
                api_url="http://127.0.0.1:28300",
                api_key="k",
                aenv=Path("/bin/true"),
                timeout=60.0,
                image_prefix_rewrites={"rocker/": "mirror.gcr.io/rocker/"},
            )
            await templates.ensure_template(
                source="alexgshaw/adaptive-rejection-sampler:20251031",
                api_url="http://127.0.0.1:28300",
                api_key="k",
                aenv=Path("/bin/true"),
                timeout=60.0,
                image_prefix_rewrites=None,
            )

        self.assertEqual(
            pulled_sources,
            [
                "docker.1ms.run/alexgshaw/adaptive-rejection-sampler:20251031",
                "docker.1ms.run/alexgshaw/adaptive-rejection-sampler:20251031",
                "docker.1ms.run/alexgshaw/adaptive-rejection-sampler:20251031",
                "alexgshaw/adaptive-rejection-sampler:20251031",
                "alexgshaw/adaptive-rejection-sampler:20251031",
            ],
        )
        # Rewritten bare, docker.io/, and already-rewritten forms converge on one alias;
        # unmatched rewrites keep the exact same alias as None.
        self.assertEqual(aliases[0], aliases[1])
        self.assertEqual(aliases[0], aliases[2])
        self.assertEqual(aliases[3], aliases[4])
        self.assertNotEqual(aliases[0], aliases[3])

    def test_dockerfile_and_oci_symmetry_and_specificity(self):
        rewrites = {
            "docker.io/": "mirror.generic/",
            "a/": "mirror.a/",
            "docker.io/alexgshaw/": "docker.1ms.run/alexgshaw/",
            "alexgshaw/adaptive-": "mirror.fast/adaptive-",
        }
        df = (
            "FROM docker.io/a/foo:1\n"
            "FROM docker.io/alexgshaw/build-pmars:20251031\n"
            "FROM alexgshaw/adaptive-rejection-sampler:20251031\n"
            "FROM docker.io/library/ubuntu:24.04\n"
            "FROM ghcr.io/org/img:1\n"
        )
        out, matched = templates._rewrite_from_prefixes(df, rewrites)
        self.assertIn("FROM mirror.a/foo:1", out)
        self.assertIn("FROM docker.1ms.run/alexgshaw/build-pmars:20251031", out)
        self.assertIn("FROM mirror.fast/adaptive-rejection-sampler:20251031", out)
        self.assertIn("FROM mirror.generic/library/ubuntu:24.04", out)
        self.assertIn("FROM ghcr.io/org/img:1", out)
        self.assertEqual(
            set(matched),
            {
                ("a/", "mirror.a/"),
                ("alexgshaw/", "docker.1ms.run/alexgshaw/"),
                ("alexgshaw/adaptive-", "mirror.fast/adaptive-"),
                ("docker.io/", "mirror.generic/"),
            },
        )

        ordered = templates._ordered_image_rewrites(rewrites)
        self.assertEqual(
            templates._rewrite_image_ref("docker.io/a/foo:1", ordered)[0],
            "mirror.a/foo:1",
        )
        self.assertEqual(
            templates._rewrite_image_ref("docker.io/alexgshaw/build-pmars:20251031", ordered)[0],
            "docker.1ms.run/alexgshaw/build-pmars:20251031",
        )
        self.assertEqual(
            templates._rewrite_image_ref("alexgshaw/adaptive-rejection-sampler:20251031", ordered)[0],
            "mirror.fast/adaptive-rejection-sampler:20251031",
        )
        self.assertEqual(
            templates._rewrite_image_ref("ghcr.io/org/img:1", ordered),
            ("ghcr.io/org/img:1", None),
        )

    def test_config_and_builder_reject_invalid_image_prefix_rewrites(self):
        for bad in (
            {"": "docker.1ms.run/"},
            {"alexgshaw/": ""},
            {"alexgshaw/": "bad host/alexgshaw/"},
            {"alexgshaw/": "x\nRUN id"},
            {"docker.io/alexgshaw/": "a/", "alexgshaw/": "b/"},
        ):
            with self.assertRaises(ValueError):
                runtime.AgentENVConfig(
                    import_path="verifiers_agentenv.runtime.AgentENVBackend",
                    image="alexgshaw/foo:1",
                    image_prefix_rewrites=bad,
                )

class NonBlockingBuildSubprocessTests(unittest.IsolatedAsyncioTestCase):
    async def test_build_does_not_block_event_loop_during_slow_popen(self):
        real_popen = templates.subprocess.Popen
        spawn_started = threading.Event()
        release_spawn = threading.Event()

        def slow_popen(argv, *args, **kwargs):
            spawn_started.set()
            release_spawn.wait(timeout=5.0)
            return real_popen([sys.executable, "-c", "import sys; sys.exit(0)"], *args, **kwargs)

        ticks = 0
        done = asyncio.Event()

        async def ticker():
            nonlocal ticks
            while not done.is_set():
                ticks += 1
                await asyncio.sleep(0.01)

        tick_task = asyncio.create_task(ticker())
        try:
            with patch.object(templates.subprocess, "Popen", side_effect=slow_popen):
                build_task = asyncio.create_task(
                    templates._build(
                        context=None,
                        source="alpine:3.20",
                        digest="d",
                        alias="test-nonblock",
                        api_url="http://127.0.0.1:28300",
                        api_key="secret-key",
                        aenv=Path("/nonexistent/aenv"),
                        seconds=10,
                        ubuntu_image=None,
                        ubuntu_apt_mirror=None,
                        flags=[],
                        build_env={},
                    )
                )
                await asyncio.to_thread(spawn_started.wait, 5.0)
                await asyncio.sleep(0.12)
                ticks_during_stall = ticks
                release_spawn.set()
                await build_task
        finally:
            done.set()
            await tick_task

        self.assertGreaterEqual(ticks_during_stall, 5)

    async def test_cancel_during_stalled_popen_terminates_late_child(self):
        real_popen = templates.subprocess.Popen
        spawn_started = threading.Event()
        release_spawn = threading.Event()
        spawned_procs: list = []

        def slow_popen(argv, *args, **kwargs):
            spawn_started.set()
            release_spawn.wait(timeout=5.0)
            p = real_popen([sys.executable, "-c", "import time; time.sleep(60)"], *args, **kwargs)
            spawned_procs.append(p)
            return p

        with patch.object(templates.subprocess, "Popen", side_effect=slow_popen):
            build_task = asyncio.create_task(
                templates._build(
                    context=None,
                    source="alpine:3.20",
                    digest="d",
                    alias="test-cancel-spawn",
                    api_url="http://127.0.0.1:28300",
                    api_key="secret-key",
                    aenv=Path("/nonexistent/aenv"),
                    seconds=10,
                    ubuntu_image=None,
                    ubuntu_apt_mirror=None,
                    flags=[],
                    build_env={},
                )
            )
            await asyncio.to_thread(spawn_started.wait, 5.0)
            build_task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await build_task
            # Unblock the worker thread; it must immediately kill and reap the late child.
            release_spawn.set()
            deadline = time.monotonic() + 5.0
            while not spawned_procs and time.monotonic() < deadline:
                await asyncio.sleep(0.02)
            self.assertEqual(len(spawned_procs), 1)
            proc = spawned_procs[0]
            while proc.poll() is None and time.monotonic() < deadline:
                await asyncio.sleep(0.02)
            self.assertIsNotNone(proc.poll())

    async def test_nonzero_exit_redacts_api_key(self):
        real_popen = templates.subprocess.Popen

        def fail_popen(argv, *args, **kwargs):
            return real_popen(
                [sys.executable, "-c", "import sys; print('leak=top-secret-xyz'); sys.exit(2)"],
                *args,
                **kwargs,
            )

        with patch.object(templates.subprocess, "Popen", side_effect=fail_popen):
            with self.assertRaises(templates.BuildError) as ctx:
                await templates._build(
                    context=None,
                    source="alpine:3.20",
                    digest="d",
                    alias="test-redact",
                    api_url="http://127.0.0.1:28300",
                    api_key="top-secret-xyz",
                    aenv=Path("/nonexistent/aenv"),
                    seconds=10,
                    ubuntu_image=None,
                    ubuntu_apt_mirror=None,
                    flags=[],
                    build_env={},
                )
        msg = str(ctx.exception)
        self.assertIn("exited 2", msg)
        self.assertIn("[redacted]", msg)
        self.assertNotIn("top-secret-xyz", msg)

    async def test_wall_timeout_kills_running_child_and_removes_tmp(self):
        real_popen = templates.subprocess.Popen
        real_mkdtemp = templates.tempfile.mkdtemp
        created_tmps: list[str] = []
        spawned_procs: list = []

        def track_mkdtemp(*args, **kwargs):
            d = real_mkdtemp(*args, **kwargs)
            created_tmps.append(d)
            return d

        def hang_popen(argv, *args, **kwargs):
            p = real_popen([sys.executable, "-c", "import time; time.sleep(60)"], *args, **kwargs)
            spawned_procs.append(p)
            return p

        with (
            patch.object(templates.tempfile, "mkdtemp", side_effect=track_mkdtemp),
            patch.object(templates.subprocess, "Popen", side_effect=hang_popen),
        ):
            with self.assertRaises(templates.BuildError) as ctx:
                await templates._build(
                    context=None,
                    source="alpine:3.20",
                    digest="d",
                    alias="test-timeout",
                    api_url="http://127.0.0.1:28300",
                    api_key="secret-key",
                    aenv=Path("/nonexistent/aenv"),
                    seconds=-59.8,  # wall_timeout = 0.2s
                    ubuntu_image=None,
                    ubuntu_apt_mirror=None,
                    flags=[],
                    build_env={},
                )
        self.assertIn("exceeded wall-clock guard", str(ctx.exception))
        self.assertEqual(len(spawned_procs), 1)
        self.assertIsNotNone(spawned_procs[0].poll())
        self.assertEqual(len(created_tmps), 1)
        self.assertFalse(Path(created_tmps[0]).exists())

    async def test_double_cancel_escalates_to_sigkill_and_removes_tmp(self):
        real_popen = templates.subprocess.Popen
        real_mkdtemp = templates.tempfile.mkdtemp
        created_tmps: list[str] = []
        spawned_procs: list = []

        def track_mkdtemp(*args, **kwargs):
            d = real_mkdtemp(*args, **kwargs)
            created_tmps.append(d)
            return d

        # Child ignores SIGTERM so a second cancellation must escalate to SIGKILL.
        child_code = (
            "import signal, time; "
            "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            "print('READY', flush=True); "
            "time.sleep(60)"
        )

        def stubborn_popen(argv, *args, **kwargs):
            p = real_popen([sys.executable, "-c", child_code], *args, **kwargs)
            spawned_procs.append(p)
            return p

        with (
            patch.object(templates.tempfile, "mkdtemp", side_effect=track_mkdtemp),
            patch.object(templates.subprocess, "Popen", side_effect=stubborn_popen),
        ):
            build_task = asyncio.create_task(
                templates._build(
                    context=None,
                    source="alpine:3.20",
                    digest="d",
                    alias="test-double-cancel",
                    api_url="http://127.0.0.1:28300",
                    api_key="secret-key",
                    aenv=Path("/nonexistent/aenv"),
                    seconds=10,
                    ubuntu_image=None,
                    ubuntu_apt_mirror=None,
                    flags=[],
                    build_env={},
                )
            )
            deadline = time.monotonic() + 5.0
            while not spawned_procs and time.monotonic() < deadline:
                await asyncio.sleep(0.02)
            # Give child a brief moment to install SIG_IGN handler
            await asyncio.sleep(0.15)
            build_task.cancel()
            await asyncio.sleep(0.10)
            # Second cancellation during 12s SIGTERM grace must escalate to SIGKILL immediately.
            build_task.cancel()
            t0 = time.monotonic()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(build_task, timeout=5.0)
            self.assertLess(time.monotonic() - t0, 3.0)

        self.assertEqual(len(spawned_procs), 1)
        self.assertIsNotNone(spawned_procs[0].poll())
        self.assertEqual(len(created_tmps), 1)
        self.assertFalse(Path(created_tmps[0]).exists())

