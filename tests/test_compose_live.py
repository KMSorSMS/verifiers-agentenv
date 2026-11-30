"""Opt-in provider test. Uses the same custom deployment as a training rollout."""

import os
import tempfile
import unittest
from pathlib import Path

from verifiers.v1.runtimes.compose import ComposeSpec

from verifiers_agentenv.runtime import AgentENVBackend, AgentENVConfig


@unittest.skipUnless(
    os.environ.get("AGENTENV_COMPOSE_SMOKE") == "1", "requires live AgentENV"
)
class LiveComposeTest(unittest.IsolatedAsyncioTestCase):
    async def test_two_services_with_built_image_dns_and_shared_volume(self):
        task = Path(self.enterContext(tempfile.TemporaryDirectory()))
        env = task / "environment"
        peer = env / "peer"
        peer.mkdir(parents=True)
        (peer / "Dockerfile").write_text(
            "FROM busybox:1.37\nCOPY message /www/message\n"
        )
        (peer / "message").write_text("peer is ready\n")
        (env / "docker-compose.yaml").write_text(
            """services:
  main:
    image: busybox:1.37
    depends_on:
      peer: {condition: service_healthy}
    volumes: [shared:/shared]
  peer:
    build: ./peer
    command: [httpd, -f, -p, "8080", -h, /www]
    healthcheck:
      test: [CMD, wget, -qO-, http://localhost:8080/message]
      interval: 1s
      retries: 20
    volumes: [shared:/shared]
volumes:
  shared: {}
"""
        )
        config = AgentENVConfig(
            import_path="verifiers_agentenv.runtime.AgentENVBackend",
            cpu=2,
            memory=2,
            sandbox_timeout=180,
        )
        deployment = AgentENVBackend(config).deploy(spec=ComposeSpec(str(task)))
        self.addAsyncCleanup(deployment.close)
        await deployment.start()
        result = await deployment.workspace.run(
            ["wget", "-qO-", "http://peer:8080/message"], {}
        )
        self.assertEqual((result.exit_code, result.stdout), (0, "peer is ready\n"))
        payload = bytes(range(256))
        await deployment.workspace.write("/shared/artifact", payload)
        await deployment.stop_execution()
        self.assertEqual(
            await deployment.target("peer").read("/shared/artifact"), payload
        )
