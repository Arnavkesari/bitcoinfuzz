from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path


class RunnerError(RuntimeError):
    pass


@dataclass
class ContainerState:
    running: bool
    exit_code: int | None


class ComposeRunner:
    def __init__(self, project_root: Path, compose_file: Path) -> None:
        self.project_root = project_root
        self.compose_file = compose_file

    def _base_cmd(self) -> list[str]:
        return [
            "docker",
            "compose",
            "-f",
            str(self.compose_file),
            "--project-directory",
            str(self.project_root),
        ]

    def _run(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        cmd = self._base_cmd() + args
        result = subprocess.run(
            cmd,
            cwd=self.project_root,
            text=True,
            capture_output=True,
            check=False,
        )
        if result.returncode != 0:
            stderr = result.stderr.strip() or result.stdout.strip()
            raise RunnerError(stderr or "docker compose command failed")
        return result

    def list_targets(self) -> set[str]:
        result = self._run(["config", "--format", "json"])
        data = json.loads(result.stdout)
        services = data.get("services", {})
        return set(services.keys())

    def start_target(self, target_name: str) -> str | None:
        self._run(["up", "-d", "--build", target_name])
        result = self._run(["ps", "-q", target_name])
        container_id = result.stdout.strip()
        return container_id or None

    def stop_target(self, target_name: str) -> None:
        self._run(["stop", target_name])

    def inspect_container_state(self, container_id: str) -> ContainerState:
        result = subprocess.run(
            [
                "docker",
                "inspect",
                "--format",
                "{{.State.Running}} {{.State.ExitCode}}",
                container_id,
            ],
            text=True,
            capture_output=True,
            check=False,
        )
        if result.returncode != 0:
            raise RunnerError(result.stderr.strip() or "unable to inspect container")
        parts = result.stdout.strip().split()
        if len(parts) != 2:
            raise RunnerError("invalid container state returned by docker inspect")
        running = parts[0].lower() == "true"
        exit_code = None if running else int(parts[1])
        return ContainerState(running=running, exit_code=exit_code)
