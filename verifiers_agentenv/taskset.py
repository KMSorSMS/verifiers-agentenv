"""Attach the original per-task build context to standard Harbor task rows."""

from collections.abc import Iterator
from pathlib import Path
from typing import Literal

from verifiers.v1.taskset import Taskset
from verifiers.v1.tasksets.harbor import HarborConfig, HarborTask, HarborTaskset
from verifiers.v1.tasksets.harbor.taskset import parse_task


class AgentENVHarborConfig(HarborConfig):
    local_tasks_dir: Path | None = None
    # Let Harbor parse Dockerfile-only tasks. The runtime builds those contexts.
    ignore_dockerfile: Literal[True] = True


class AgentENVHarborTask(HarborTask):
    def grading_task(self, runtime, *, scoring):
        grader = super().grading_task(runtime, scoring=scoring)
        if scoring.mode != "isolated":
            return grader
        directory = Path(self.data.task_dir)
        if self.data.verifier and (directory / "tests/docker-compose.yaml").is_file():
            source = directory / "tests/docker-compose.yaml"
        elif (
            self.data.verifier_image is None
            and (self.data.verifier is None or self.data.verifier.fresh_copy)
            and (directory / "environment/docker-compose.yaml").is_file()
        ):
            # A fresh copy needs the whole project, including sidecars. The
            # running main container's image name is local to its guest.
            source = directory / "environment/docker-compose.yaml"
        else:
            return grader
        return grader.with_data(image=source.resolve().as_uri())


class AgentENVTaskset(HarborTaskset, Taskset[HarborTask, AgentENVHarborConfig]):
    def _local_tasks(self, root: Path) -> Iterator[HarborTask]:
        root = root.resolve(strict=True)
        wanted = set(self.config.tasks) if self.config.tasks is not None else None
        directories = [
            p.parent
            for p in sorted(root.rglob("task.toml"))
            if wanted is None or p.parent.name in wanted
        ]
        if not directories:
            raise ValueError(f"No matching Harbor tasks in {root}")
        if wanted and (missing := wanted - {p.name for p in directories}):
            raise ValueError(f"Unknown Harbor tasks in {root}: {sorted(missing)}")
        for idx, directory in enumerate(directories):
            yield HarborTask(parse_task(directory, idx, self.config), self.config.task)

    def load(self) -> Iterator[HarborTask]:
        root = self.config.local_tasks_dir
        tasks = super().load() if root is None else self._local_tasks(root)
        for task in tasks:
            directory = Path(task.data.task_dir).resolve()
            env = directory / "environment"
            tests = directory / "tests"
            changes = {}
            # A declared OCI image has precedence, just as it does in Harbor.
            solver_compose = (env / "docker-compose.yaml").is_file()
            if solver_compose:
                changes["upload_environment"] = False
                changes["compose_build_dockerfile"] = (env / "Dockerfile").is_file()
            elif not task.data.image and (env / "Dockerfile").is_file():
                changes["image"] = env.as_uri()
                changes["upload_environment"] = False
            if task.data.verifier and not task.data.verifier_image:
                if (tests / "docker-compose.yaml").is_file():
                    changes["verifier_image"] = (tests / "docker-compose.yaml").as_uri()
                elif (tests / "Dockerfile").is_file():
                    changes["verifier_image"] = tests.as_uri()
            yield AgentENVHarborTask(task.data.model_copy(update=changes), task.config)
