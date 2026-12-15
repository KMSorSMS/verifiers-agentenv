import asyncio
import os
import unittest
from contextlib import suppress
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from e2b import SandboxNotFoundException
from e2b.envd.process import process_pb2

from verifiers.v1.errors import SandboxError
from verifiers_agentenv import deployment as deployment_module
from verifiers_agentenv import runtime as runtime_module
from verifiers_agentenv.runtime import AgentENVProcess


def start(pid=7):
    event = process_pb2.ProcessEvent()
    event.start.pid = pid
    return SimpleNamespace(event=event)


def data(out=b"", err=b""):
    event = process_pb2.ProcessEvent()
    if out:
        event.data.stdout = out
    elif err:
        event.data.stderr = err
    return SimpleNamespace(event=event)


def end(code=0):
    event = process_pb2.ProcessEvent()
    event.end.exit_code = code
    return SimpleNamespace(event=event)


class ScriptedEvents:
    """One frame per ``__anext__``; a ``None`` delay blocks forever."""

    def __init__(self, script):
        self.script = list(script)
        self.closed = False

    async def __anext__(self):
        if not self.script:
            await asyncio.Event().wait()
        delay, item = self.script.pop(0)
        if delay is None:
            await asyncio.Event().wait()
        if delay:
            await asyncio.sleep(delay)
        return item

    async def aclose(self):
        self.closed = True


def sandbox(state="running", pids=(7,), info_error=None, list_error=None):
    box = SimpleNamespace(sandbox_id="sb-test-1")
    if info_error is not None:
        box.get_info = AsyncMock(side_effect=info_error)
    else:
        box.get_info = AsyncMock(return_value=SimpleNamespace(state=state))
    if list_error is not None:
        list_mock = AsyncMock(side_effect=list_error)
    else:
        list_mock = AsyncMock(return_value=[SimpleNamespace(pid=pid) for pid in pids])
    box.commands = SimpleNamespace(list=list_mock)
    return box


class StreamWatchdogTests(unittest.IsolatedAsyncioTestCase):
    async def exit_code(self, events, box, timeout=3.0, idle=0.05):
        process = AgentENVProcess(box, SimpleNamespace(), 7, events, idle)
        return await asyncio.wait_for(process.wait(), timeout)

    async def test_normal_exit_returns_code(self):
        events = ScriptedEvents([(0, start()), (0, data(b"hi")), (0, end(3))])
        self.assertEqual(await self.exit_code(events, sandbox()), 3)

    async def test_dead_sandbox_fails_instead_of_hanging(self):
        events = ScriptedEvents([(0, start()), (None, None)])
        box = sandbox(info_error=SandboxNotFoundException("gone"))
        with self.assertRaisesRegex(SandboxError, "sandbox died"):
            await self.exit_code(events, box)
        self.assertTrue(events.closed)

    async def test_silent_but_alive_stream_keeps_its_pending_frame(self):
        # A late frame must still arrive: the watchdog may not cancel ``anext``.
        events = ScriptedEvents([(0, start()), (0.2, data(b"late")), (0, end(0))])
        box = sandbox()
        self.assertEqual(await self.exit_code(events, box), 0)
        self.assertGreaterEqual(box.get_info.await_count, 2)

    async def test_vanished_process_in_live_sandbox(self):
        events = ScriptedEvents([(0, start()), (None, None)])
        box = sandbox(pids=(99,))
        with self.assertRaisesRegex(SandboxError, "sandbox died"):
            await self.exit_code(events, box)

    async def test_buffered_exit_survives_dead_probe(self):
        # Simulate event-loop stall past idle_timeout: PID already exited (absent from
        # commands.list()), while its buffered data + end frames arrive during the grace drain.
        events = ScriptedEvents([(0, start()), (0.07, data(b"KeyError")), (0, end(1))])
        box = sandbox(pids=(99,))
        process = AgentENVProcess(box, SimpleNamespace(), 7, events, idle_timeout=0.05)
        code = await asyncio.wait_for(process.wait(), timeout=3.0)
        self.assertEqual(code, 1)
        out = b"".join([chunk async for chunk in process.stdout])
        self.assertEqual(out, b"KeyError")

    async def test_stale_frame_after_dead_probe_still_fails_within_grace(self):
        # If one buffered frame arrives after dead probe and the stream then stalls forever,
        # draining_dead stays active and fails within grace instead of another full idle_timeout.
        events = ScriptedEvents([(0, start()), (0.07, data(b"partial")), (None, None)])
        box = sandbox(pids=(99,))
        with self.assertRaisesRegex(SandboxError, "sandbox died"):
            await self.exit_code(events, box, timeout=1.0, idle=0.05)

    async def test_unknown_verdict_gives_up_after_three_probes(self):
        events = ScriptedEvents([(0, start()), (None, None)])
        box = sandbox(info_error=RuntimeError("tunnel down"))
        with self.assertRaisesRegex(SandboxError, "unreachable"):
            await self.exit_code(events, box, timeout=5.0)

    async def test_envd_list_failure_gives_up_after_three_probes(self):
        # Control plane still reports running, but guest envd is unreachable
        # (e.g. task brought eth0 down). Watchdog must fail after 3 probes.
        events = ScriptedEvents([(0, start()), (None, None)])
        box = sandbox(list_error=TimeoutError("envd timeout"))
        with self.assertLogs(runtime_module.logger, level="WARNING") as logs:
            with self.assertRaisesRegex(SandboxError, "unreachable"):
                await self.exit_code(events, box, timeout=5.0)
        self.assertTrue(events.closed)
        self.assertEqual(box.commands.list.await_count, runtime_module.MAX_UNREACHABLE_PROBES)
        self.assertTrue(any("envd probe failed" in msg for msg in logs.output))

    async def test_envd_transient_list_failure_recovers(self):
        # Two transient envd probe errors followed by healthy probes must survive.
        calls = 0

        async def flaky_list(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls <= 2:
                raise TimeoutError(f"blip {calls}")
            return [SimpleNamespace(pid=7)]

        events = ScriptedEvents([(0, start()), (0.28, data(b"ok")), (0, end(0))])
        box = sandbox(list_error=flaky_list)
        self.assertEqual(await self.exit_code(events, box, timeout=5.0, idle=0.05), 0)
        self.assertGreaterEqual(calls, 3)


class LeaseTests(unittest.IsolatedAsyncioTestCase):
    def backend(self, **overrides):
        params = dict(
            import_path="verifiers_agentenv.runtime.AgentENVBackend",
            image="ubuntu:24.04",
            sandbox_timeout=1,
        )
        params.update(overrides)
        config = runtime_module.AgentENVConfig(**params)
        return runtime_module.AgentENVBackend(config)

    async def test_renewal_survives_a_transient_failure(self):
        backend = self.backend()
        box = SimpleNamespace(set_timeout=AsyncMock(side_effect=[RuntimeError("blip"), None]))
        backend._sandbox = box
        with (
            patch.object(runtime_module, "LEASE_RETRY_BASE_S", 0.01),
            patch.object(runtime_module, "LEASE_RETRY_MAX_S", 0.02),
        ):
            lease = asyncio.create_task(backend._renew_lease())
            await asyncio.sleep(1.2)
            lease.cancel()
            with suppress(asyncio.CancelledError):
                await lease
        self.assertGreaterEqual(box.set_timeout.await_count, 2)

    async def test_teardown_cancels_the_lease(self):
        backend = self.backend()
        box = SimpleNamespace(
            set_timeout=AsyncMock(return_value=None), kill=AsyncMock(return_value=None)
        )
        backend._sandbox = box
        backend._lease = asyncio.create_task(backend._renew_lease())
        await asyncio.sleep(0.05)
        await backend.teardown()
        self.assertIsNone(backend._lease)
        self.assertIsNone(backend._sandbox)
        box.kill.assert_awaited_once()

    async def test_lease_stops_at_max_sandbox_lifetime_and_warns_periodically(self):
        backend = self.backend(
            sandbox_timeout=1,
            max_sandbox_lifetime=0.9,
            lease_warn_interval=0.25,
        )
        box = SimpleNamespace(
            sandbox_id="sb-cap-1", set_timeout=AsyncMock(return_value=None)
        )
        backend._sandbox = box
        with (
            patch.object(runtime_module, "LEASE_MIN_INTERVAL_S", 0.05),
            self.assertLogs(runtime_module.logger, level="WARNING") as logs,
        ):
            await asyncio.wait_for(backend._renew_lease(), timeout=2.0)
        # Renewals occurred (interval=1/3=0.333s) and all renewed timeouts were clamped <= 1s
        self.assertGreaterEqual(box.set_timeout.await_count, 2)
        for call in box.set_timeout.await_args_list:
            self.assertLessEqual(call.args[0], 1)
        running_warns = [m for m in logs.output if "has been running for" in m]
        cap_warns = [m for m in logs.output if "reached max_sandbox_lifetime" in m]
        self.assertGreaterEqual(len(running_warns), 2)
        self.assertEqual(len(cap_warns), 1)

    async def test_lease_warn_interval_none_disables_periodic_warnings(self):
        backend = self.backend(
            sandbox_timeout=1,
            max_sandbox_lifetime=0.2,
            lease_warn_interval=None,
        )
        box = SimpleNamespace(
            sandbox_id="sb-cap-2", set_timeout=AsyncMock(return_value=None)
        )
        backend._sandbox = box
        with self.assertLogs(runtime_module.logger, level="WARNING") as logs:
            await asyncio.wait_for(backend._renew_lease(), timeout=1.0)
        self.assertFalse(any("has been running for" in m for m in logs.output))
        self.assertTrue(any("reached max_sandbox_lifetime" in m for m in logs.output))

    async def test_lease_clamps_renew_timeout_to_remaining_lifetime(self):
        # sandbox_timeout=2 -> renew interval 2/3=0.67s; at t=0.67s only ~0.13s remains
        # before max_sandbox_lifetime=0.8s, so set_timeout must be clamped to 1s (<2s).
        backend = self.backend(
            sandbox_timeout=2,
            max_sandbox_lifetime=0.8,
            lease_warn_interval=None,
        )
        box = SimpleNamespace(
            sandbox_id="sb-cap-3", set_timeout=AsyncMock(return_value=None)
        )
        backend._sandbox = box
        with (
            patch.object(runtime_module, "LEASE_MIN_INTERVAL_S", 0.05),
            self.assertLogs(runtime_module.logger, level="WARNING"),
        ):
            await asyncio.wait_for(backend._renew_lease(), timeout=2.0)
        self.assertEqual(box.set_timeout.await_count, 1)
        self.assertEqual(box.set_timeout.await_args_list[0].args[0], 1)

    def test_initial_sandbox_timeout_clamps_without_polluting_dump(self):
        backend = self.backend(sandbox_timeout=1800, max_sandbox_lifetime=120)
        self.assertEqual(backend.config.initial_sandbox_timeout, 120)
        self.assertNotIn(
            "initial_sandbox_timeout", backend.config.model_dump(mode="json")
        )

    async def test_compose_guest_starts_and_stops_lease_with_clamped_timeout(self):
        config = runtime_module.AgentENVConfig(
            import_path="verifiers_agentenv.runtime.AgentENVBackend",
            sandbox_timeout=1800,
            max_sandbox_lifetime=120,
        )
        guest = deployment_module._ComposeGuest(config, object(), {})
        box = SimpleNamespace(
            sandbox_id="sb-compose-1", set_timeout=AsyncMock(return_value=None)
        )
        with (
            patch.dict(os.environ, {"E2B_API_KEY": "test-key"}),
            patch.object(
                deployment_module,
                "start_compose_project",
                AsyncMock(return_value="sb-compose-1"),
            ),
            patch.object(
                deployment_module.AsyncSandbox,
                "connect",
                AsyncMock(return_value=box),
            ) as connect,
            patch.object(
                deployment_module.AsyncSandbox, "kill", AsyncMock(return_value=None)
            ) as kill,
        ):
            await guest.start()
            self.assertEqual(connect.await_args.kwargs["timeout"], 120)
            lease = guest._lease
            self.assertIsNotNone(lease)
            self.assertFalse(lease.done())
            await guest.teardown()
            self.assertIsNone(guest._lease)
            self.assertTrue(lease.done())
            kill.assert_awaited_once()
            self.assertEqual(kill.await_args.args[0], "sb-compose-1")

    async def test_compose_guest_cleanup_cancels_lease(self):
        config = runtime_module.AgentENVConfig(
            import_path="verifiers_agentenv.runtime.AgentENVBackend",
            sandbox_timeout=1800,
            max_sandbox_lifetime=120,
        )
        guest = deployment_module._ComposeGuest(config, object(), {})
        guest._owned_id = "sb-compose-2"
        guest._sandbox = SimpleNamespace(
            sandbox_id="sb-compose-2", set_timeout=AsyncMock(return_value=None)
        )
        guest._start_lease()
        lease = guest._lease
        assert lease is not None
        with (
            patch.dict(os.environ, {"E2B_API_KEY": "test-key"}),
            patch.object(deployment_module.Sandbox, "kill") as sync_kill,
        ):
            guest.cleanup()
        with suppress(asyncio.CancelledError):
            await lease
        self.assertIsNone(guest._lease)
        self.assertTrue(lease.cancelled())
        sync_kill.assert_called_once()
        self.assertEqual(sync_kill.call_args.args[0], "sb-compose-2")


if __name__ == "__main__":
    unittest.main()
