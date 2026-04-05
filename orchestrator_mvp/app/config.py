from __future__ import annotations

import os
from pathlib import Path


class Settings:
    def __init__(self) -> None:
        workspace_root = Path(__file__).resolve().parents[2]
        self.project_root = Path(os.getenv("ORCH_PROJECT_ROOT", str(workspace_root))).resolve()
        self.compose_file = Path(
            os.getenv("ORCH_COMPOSE_FILE", str(self.project_root / "docker-compose.yml"))
        ).resolve()
        self.db_path = Path(
            os.getenv("ORCH_DB_PATH", str(self.project_root / ".dist" / "orchestrator.db"))
        ).resolve()
        self.reconcile_interval_seconds = int(os.getenv("ORCH_RECONCILE_INTERVAL_SECONDS", "5"))


settings = Settings()
