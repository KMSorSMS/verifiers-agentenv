import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from verifiers.v1.errors import SandboxError
from verifiers.v1.tasksets.harbor.taskset import verifier_box_data
from verifiers.v1.utils.compile import resolve_runtime_config
from verifiers.v1.utils.loaders import load_taskset, taskset_config_type
from verifiers_agentenv import AgentENVTaskset, compose_project, templates
from verifiers_agentenv.compose_service import ComposeServiceBackend
from verifiers_agentenv.runtime import AgentENVBackend, AgentENVConfig


def make_task(root, name, *, image=False, separate=False):
    task = root / name
    env = task / "environment"
    env.mkdir(parents=True)
    (env / "Dockerfile").write_text(
        "FROM ubuntu:24.04\nWORKDIR /custom\nCOPY seed /app/seed\n"
    )
    (env / "seed").write_bytes(b"seed")
    (task / "instruction.md").write_text("Sort the files.")
    tests = task / "tests"
    tests.mkdir()
    (tests / "test.sh").write_text("exit 0")
    config = (
        'version = "1.0"\n[environment]\ncpus = 1\nmemory = "2G"\nstorage = "10G"\n'
    )
    if image:
        config += 'docker_image = "example.org/sample:v1"\n'
    if separate:
        config += '[verifier]\nenvironment_mode = "separate"\n'
        (tests / "Dockerfile").write_text("FROM ubuntu:24.04\nCOPY . /tests\n")
    (task / "task.toml").write_text(config)
    return task


class PluginTests(unittest.TestCase):
    def test_discovery_and_per_row_sources(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = make_task(root / "nested", "first")
            other = make_task(root, "other", image=True, separate=True)
            config = taskset_config_type("verifiers-agentenv")(
                id="verifiers-agentenv",
                local_tasks_dir=root,
            )
            taskset = load_taskset(config)
            self.assertIsInstance(taskset, AgentENVTaskset)
            a, b = list(taskset.load())
            self.assertEqual(a.data.image, (first / "environment").as_uri())
            self.assertEqual(a.data.prompt, "Sort the files.")
            self.assertFalse(a.data.upload_environment)
            self.assertEqual(b.data.image, "example.org/sample:v1")
            self.assertEqual(
                verifier_box_data(b.data).image, (other / "tests").as_uri()
            )
            runtime = AgentENVConfig(
                import_path="verifiers_agentenv.runtime.AgentENVBackend"
            )
            resolved = resolve_runtime_config(runtime, a)
            self.assertEqual(
                (resolved.image, resolved.cpu, resolved.memory, resolved.disk),
                (a.data.image, 1, 2, 10),
            )
            filtered = load_taskset(config.model_copy(update={"tasks": ["other"]}))
            self.assertEqual([t.data.image for t in filtered.load()], [b.data.image])

    def test_registry_taskset_uses_native_loader(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            make_task(root, "registered")
            cfg = taskset_config_type("verifiers-agentenv")(id="verifiers-agentenv")
            with patch(
                "verifiers.v1.tasksets.harbor.taskset.dataset_dir", return_value=root
            ):
                (row,) = AgentENVTaskset(cfg).load()
            self.assertEqual(row.data.image, (root / "registered/environment").as_uri())


class TemplateTests(unittest.IsolatedAsyncioTestCase):
    def test_global_ubuntu_mirror_leaves_other_tasks_intact(self):
        with tempfile.TemporaryDirectory() as directory:
            dockerfile = Path(directory) / "Dockerfile"
            source = "FROM debian:12\nWORKDIR /app\n"
            dockerfile.write_text(source)
            templates._configure_dockerfile(
                dockerfile, "mirror.example/ubuntu:24.04", None
            )
            self.assertEqual(dockerfile.read_text(), source)

    async def test_restricted_runtime_applies_agent_then_grading_network(self):
        backend = AgentENVBackend(
            AgentENVConfig(
                import_path="verifiers_agentenv.runtime.AgentENVBackend",
                allow=[],
            )
        )
        backend._sandbox = AsyncMock()
        await backend.prepare_execution(["http://192.168.200.15:28303/v1"])
        backend._sandbox.update_network.assert_awaited_with(
            {"allow_out": ["192.168.200.15"], "deny_out": ["0.0.0.0/0"]},
            request_timeout=15,
        )
        await backend.prepare_execution(None)
        backend._sandbox.update_network.assert_awaited_with(
            {"allow_out": [], "deny_out": []},
            request_timeout=15,
        )

    async def test_concurrent_build_and_context_invalidation(self):
        with tempfile.TemporaryDirectory() as folder:
            context = make_task(Path(folder), "a b") / "environment"
            store = {}
            built = []

            async def build(folder, source, digest, name, *args):
                built.append(name)
                await asyncio.sleep(0.01)
                store[name] = templates.Template(name, "ready", 65536)

            settings = {
                "source": context.as_uri(),
                "api_key": "fixture",
                "aenv": Path("aenv"),
                "api_url": "http://localhost",
                "timeout": 2,
                "cpu": 1,
                "memory": 2,
            }
            with (
                patch.object(templates, "_build", side_effect=build),
                patch.object(
                    templates,
                    "_lookup",
                    side_effect=lambda url, key, name, timeout: store.get(name),
                ),
            ):
                results = await asyncio.gather(
                    *(templates.ensure_template(**settings) for _ in range(5))
                )
                self.assertEqual(len(built), 1)
                self.assertTrue(all(template == results[0] for template in results))
                self.assertEqual(
                    await templates.ensure_template(**settings), results[0]
                )
                (context / "seed").write_bytes(b"updated")
                self.assertNotEqual(
                    await templates.ensure_template(**settings), results[0]
                )
                self.assertEqual(len(built), 2)
                await templates.ensure_template(**{**settings, "cpu": 2})
                self.assertEqual(len(built), 3)

    async def test_provider_alias_race_and_auth_errors(self):
        settings = {
            "source": "example.org/test:v1",
            "api_key": "fixture",
            "aenv": Path("aenv"),
            "api_url": "http://localhost",
            "timeout": 2,
        }
        other = templates.Template("winner", "ready", 65536)
        with (
            patch.object(
                templates, "_build", side_effect=templates.BuildError("alias exists")
            ),
            patch.object(
                templates,
                "_lookup",
                side_effect=[None, other],
            ),
        ):
            self.assertEqual(await templates.ensure_template(**settings), other)
        with (
            patch.object(templates, "_lookup", side_effect=RuntimeError("HTTP 401")),
            patch.object(
                templates,
                "_build",
                new_callable=AsyncMock,
            ) as build,
        ):
            with self.assertRaisesRegex(RuntimeError, "401"):
                await templates.ensure_template(**settings)
            build.assert_not_awaited()


    def test_curl_guard_injects_build_arg_and_curlrc(self):
        with tempfile.TemporaryDirectory() as directory:
            dockerfile = Path(directory) / "Dockerfile"
            dockerfile.write_text("FROM ubuntu:24.04\nRUN echo hi\n")
            templates._configure_dockerfile(dockerfile, None, None, curl_guard=True)
            text = dockerfile.read_text()
            self.assertIn("ARG CURL_HOME=/etc/seta-build-curl", text)
            self.assertIn("speed-time = 30", text)
            self.assertLess(text.index("speed-time = 30"), text.index("RUN echo hi"))

    def test_curl_guard_reapplies_after_user_switch(self):
        with tempfile.TemporaryDirectory() as directory:
            dockerfile = Path(directory) / "Dockerfile"
            dockerfile.write_text(
                "FROM ubuntu:24.04\nRUN echo first\nUSER root\nRUN echo second\n"
            )
            templates._configure_dockerfile(dockerfile, None, None, curl_guard=True)
            text = dockerfile.read_text()
            self.assertEqual(text.count("speed-time = 30"), 2)
            self.assertLess(
                text.rindex("speed-time = 30"), text.index("RUN echo second")
            )

    def test_compose_prepare_builds_enables_curl_guard(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            task_root = base / "task"
            env_dir = task_root / "environment"
            env_dir.mkdir(parents=True)
            dockerfile = env_dir / "Dockerfile"
            dockerfile.write_text("FROM ubuntu:24.04\nRUN echo compose\n")
            document = {
                "services": {
                    "main": {
                        "build": {"context": ".", "dockerfile": "Dockerfile"},
                    }
                }
            }
            config = AgentENVConfig(
                import_path="verifiers_agentenv.runtime.AgentENVBackend"
            )
            build_names, _ = compose_project._prepare_builds(
                document, task_root, env_dir, config
            )
            self.assertEqual(build_names, ["main"])
            text = dockerfile.read_text()
            self.assertIn("ARG CURL_HOME=/etc/seta-build-curl", text)
            self.assertIn("speed-time = 30", text)
            self.assertLess(text.index("speed-time = 30"), text.index("RUN echo compose"))

    def test_compose_service_shares_scripts_dir(self):
        self.assertEqual(ComposeServiceBackend.scripts_dir, AgentENVBackend.scripts_dir)
        self.assertEqual(ComposeServiceBackend.scripts_dir, "/var/tmp/vf-scripts")

    async def test_build_error_inherits_and_surfaces_as_sandbox_error(self):
        self.assertTrue(issubclass(templates.BuildError, SandboxError))
        config = AgentENVConfig(
            import_path="verifiers_agentenv.runtime.AgentENVBackend",
            image="ubuntu:24.04",
        )
        backend = AgentENVBackend(config)
        with (
            patch.dict(os.environ, {"E2B_API_KEY": "fixture"}),
            patch(
                "verifiers_agentenv.runtime.ensure_template",
                AsyncMock(side_effect=templates.BuildError("build exited 1")),
            ),
        ):
            with self.assertRaises(SandboxError) as ctx:
                await backend.start()
        self.assertIs(type(ctx.exception), SandboxError)
        self.assertIn("build exited 1", str(ctx.exception))

    async def test_transient_build_error_retries_with_r2_alias(self):
        with tempfile.TemporaryDirectory() as folder:
            context = make_task(Path(folder), "flaky") / "environment"
            store = {}
            built = []

            async def build(folder, source, digest, name, *args):
                built.append(name)
                if len(built) == 1:
                    store[name] = templates.Template(name, "error", 0)
                    raise templates.BuildError("transient DNS timeout")
                store[name] = templates.Template(name, "ready", 65536)

            settings = {
                "source": context.as_uri(),
                "api_key": "fixture",
                "aenv": Path("aenv"),
                "api_url": "http://localhost",
                "timeout": 120,
                "build_retries": 1,
                "retry_delay_s": 0,
            }
            with (
                patch.object(templates, "_build", side_effect=build),
                patch.object(
                    templates,
                    "_lookup",
                    side_effect=lambda url, key, name, timeout: store.get(name),
                ),
            ):
                results = await asyncio.gather(
                    *(templates.ensure_template(**settings) for _ in range(4))
                )
            self.assertEqual(len(built), 2)
            self.assertTrue(built[1].endswith("-r2"))
            self.assertTrue(all(r.id == built[1] and r.status == "ready" for r in results))

    def test_ensure_template_retries_when_waited_build_ends_in_error(self) -> None:
        """If another worker's in-flight build finishes in error, retry on -r2."""
        from verifiers_agentenv import templates

        with tempfile.TemporaryDirectory() as tmp:
            ctx = Path(tmp)
            (ctx / "Dockerfile").write_text("FROM alpine:3.20\n")
            states: dict[str, list[templates.Template | None]] = {}
            built_aliases: list[str] = []

            def fake_lookup(api_url, api_key, alias, timeout):
                if alias.endswith("-r2"):
                    if alias in built_aliases:
                        return templates.Template(id="tpl-r2", status="ready", disk_mb=4096)
                    return None
                seq = states.setdefault(
                    alias,
                    [
                        templates.Template(id="tpl-1", status="building", disk_mb=4096),
                        templates.Template(id="tpl-1", status="error", disk_mb=4096),
                    ],
                )
                return seq.pop(0) if len(seq) > 1 else seq[0]

            async def fake_build(context, source, digest, alias, *args, **kwargs):
                built_aliases.append(alias)

            async def fast_sleep(_delay):
                return None

            with (
                unittest.mock.patch.object(templates, "_lookup", side_effect=fake_lookup),
                unittest.mock.patch.object(templates, "_build", side_effect=fake_build),
                unittest.mock.patch.object(templates.asyncio, "sleep", side_effect=fast_sleep),
            ):
                tpl = asyncio.run(
                    templates.ensure_template(
                        source=ctx.as_uri(),
                        cpu=1,
                        memory=1,
                        terminal_only=True,
                        api_url="http://127.0.0.1:28300",
                        api_key="k",
                        aenv=Path("aenv"),
                        timeout=60,
                        build_retries=2,
                        retry_delay_s=0.0,
                    )
                )
            self.assertEqual(tpl.id, "tpl-r2")
            self.assertEqual(len(built_aliases), 1)
            self.assertTrue(built_aliases[0].endswith("-r2"))

    def test_inline_apt_and_uv_installer_mirrors_rewritten(self):
        with tempfile.TemporaryDirectory() as directory:
            dockerfile = Path(directory) / "Dockerfile"
            dockerfile.write_text(
                "FROM debian:bookworm-slim\n"
                "RUN echo 'deb [trusted=yes] http://deb.debian.org/debian bookworm main' > /etc/apt/sources.list && "
                "echo 'deb http://security.debian.org/debian-security bookworm-security main' >> /etc/apt/sources.list\n"
                "RUN curl -LsSf https://astral.sh/uv/0.10.11/install.sh | sh\n"
                "RUN curl -LsSf https://astral.sh/uv/install.sh | sh\n"
            )
            templates._configure_dockerfile(
                dockerfile,
                None,
                None,
                env_names={
                    "APT_MIRROR_ROOT": "http://mirrors.tuna.tsinghua.edu.cn",
                    "UV_INSTALLER_GITHUB_BASE_URL": "https://gh-proxy.com/https://github.com",
                },
                curl_guard=True,
            )
            text = dockerfile.read_text()
            self.assertIn("http://mirrors.tuna.tsinghua.edu.cn/debian bookworm main", text)
            self.assertIn(
                "http://mirrors.tuna.tsinghua.edu.cn/debian-security bookworm-security main",
                text,
            )
            self.assertNotIn("http://deb.debian.org/debian", text)
            self.assertIn(
                "https://gh-proxy.com/https://github.com/astral-sh/uv/releases/download/0.10.11/uv-installer.sh",
                text,
            )
            self.assertIn(
                "https://gh-proxy.com/https://github.com/astral-sh/uv/releases/latest/download/uv-installer.sh",
                text,
            )

    async def test_zombie_waiting_template_cleaned_and_retried_after_build_error(self):
        with tempfile.TemporaryDirectory() as folder:
            context = make_task(Path(folder), "zombie") / "environment"
            store: dict[str, templates.Template] = {}
            built: list[str] = []
            deleted: list[str] = []

            async def build(folder, source, digest, name, *args):
                built.append(name)
                if len(built) == 1:
                    store[name] = templates.Template("tpl-zombie", "waiting", 0)
                    raise templates.BuildError("AgentENV build exited 1\nConnection reset")
                store[name] = templates.Template("tpl-ok", "ready", 65536)

            def fake_delete(api_url, api_key, tid, timeout):
                deleted.append(tid)
                for k in [k for k, v in store.items() if v.id == tid]:
                    store.pop(k, None)
                return True

            settings = {
                "source": context.as_uri(),
                "api_key": "fixture",
                "aenv": Path("aenv"),
                "api_url": "http://localhost",
                "timeout": 120,
                "build_retries": 1,
                "retry_delay_s": 0,
            }
            with (
                patch.object(templates, "_build", side_effect=build),
                patch.object(
                    templates,
                    "_lookup",
                    side_effect=lambda url, key, name, timeout: store.get(name),
                ),
                patch.object(templates, "_delete_template", side_effect=fake_delete),
            ):
                result = await templates.ensure_template(**settings)
            self.assertEqual(result.id, "tpl-ok")
            self.assertEqual(deleted, ["tpl-zombie"])
            self.assertEqual(len(built), 2)

    async def test_stale_preexisting_waiting_template_is_deleted_and_rebuilt(self):
        import time

        with tempfile.TemporaryDirectory() as folder:
            context = make_task(Path(folder), "stale") / "environment"
            stale_tpl = templates.Template(
                "tpl-stale", "waiting", 0, updated_at=time.time() - 3600
            )
            store: dict[str, templates.Template] = {}
            deleted: list[str] = []
            built: list[str] = []

            def fake_lookup(url, key, name, timeout):
                if name not in store and not deleted:
                    store[name] = stale_tpl
                return store.get(name)

            def fake_delete(api_url, api_key, tid, timeout):
                deleted.append(tid)
                for k in [k for k, v in store.items() if v.id == tid]:
                    store.pop(k, None)
                return True

            async def build(folder, source, digest, name, *args):
                built.append(name)
                store[name] = templates.Template("tpl-fresh", "ready", 65536)

            with (
                patch.object(templates, "_lookup", side_effect=fake_lookup),
                patch.object(templates, "_delete_template", side_effect=fake_delete),
                patch.object(templates, "_build", side_effect=build),
            ):
                result = await templates.ensure_template(
                    source=context.as_uri(),
                    api_key="fixture",
                    aenv=Path("aenv"),
                    api_url="http://localhost",
                    timeout=120,
                    build_retries=1,
                    retry_delay_s=0,
                )
            self.assertEqual(result.id, "tpl-fresh")
            self.assertEqual(deleted, ["tpl-stale"])
            self.assertEqual(len(built), 1)


if __name__ == "__main__":
    unittest.main()
