from __future__ import annotations

import threading
import uuid
from datetime import datetime
from typing import Any

from .db import DB, utc_now_iso
from .models import ACTIVE_STATES, ALLOWED_TRANSITIONS, CampaignStatus, RestartPolicy
from .runner import ComposeRunner, RunnerError


class NotFoundError(RuntimeError):
    pass


class ValidationError(RuntimeError):
    pass


class CampaignService:
    def __init__(self, db: DB, runner: ComposeRunner) -> None:
        self.db = db
        self.runner = runner
        self._lock = threading.Lock()

    def _row_campaign(self, campaign_id: str) -> dict[str, Any]:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM campaigns WHERE id = ?", (campaign_id,)).fetchone()
        campaign = self.db.row_to_dict(row)
        if campaign is None:
            raise NotFoundError(f"campaign {campaign_id} not found")
        return campaign

    def _latest_run(self, campaign_id: str) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM runs WHERE campaign_id = ? ORDER BY attempt DESC LIMIT 1",
                (campaign_id,),
            ).fetchone()
        return self.db.row_to_dict(row)

    def _transition(
        self,
        conn,
        campaign_id: str,
        new_status: CampaignStatus,
        reason: str,
        triggered_by: str,
        last_error: str | None = None,
    ) -> None:
        row = conn.execute("SELECT status FROM campaigns WHERE id = ?", (campaign_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"campaign {campaign_id} not found")

        current = CampaignStatus(row["status"])
        if new_status == current:
            return

        allowed = ALLOWED_TRANSITIONS.get(current, set())
        if new_status not in allowed:
            raise ValidationError(
                f"invalid transition: {current.value} -> {new_status.value}"
            )

        now = utc_now_iso()
        conn.execute(
            """
            UPDATE campaigns
            SET status = ?, updated_at = ?, last_error = ?
            WHERE id = ?
            """,
            (new_status.value, now, last_error, campaign_id),
        )
        conn.execute(
            """
            INSERT INTO transition_events(campaign_id, from_status, to_status, reason, triggered_by, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (campaign_id, current.value, new_status.value, reason, triggered_by, now),
        )

    def create_campaign(
        self,
        target_name: str,
        requested_by: str,
        restart_policy: RestartPolicy,
        max_restarts: int,
    ) -> dict[str, Any]:
        targets = self.runner.list_targets()
        if target_name not in targets:
            raise ValidationError(f"unknown target {target_name}")

        now = utc_now_iso()
        campaign_id = str(uuid.uuid4())
        with self.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO campaigns(
                    id, target_name, requested_by, status, created_at, updated_at, last_error, restart_policy, max_restarts, restart_attempts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    campaign_id,
                    target_name,
                    requested_by,
                    CampaignStatus.REQUESTED.value,
                    now,
                    now,
                    None,
                    restart_policy.value,
                    max_restarts,
                    0,
                ),
            )
            conn.execute(
                """
                INSERT INTO transition_events(campaign_id, from_status, to_status, reason, triggered_by, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    campaign_id,
                    None,
                    CampaignStatus.REQUESTED.value,
                    "campaign_created",
                    requested_by,
                    now,
                ),
            )
        return self._row_campaign(campaign_id)

    def list_campaigns(self, status_filter: str, limit: int) -> list[dict[str, Any]]:
        query = "SELECT * FROM campaigns"
        params: tuple[Any, ...] = ()

        if status_filter == "active":
            placeholders = ", ".join("?" for _ in ACTIVE_STATES)
            query += f" WHERE status IN ({placeholders})"
            params = tuple(s.value for s in ACTIVE_STATES)
        elif status_filter == "recent":
            terminal_states = (
                CampaignStatus.SUCCEEDED,
                CampaignStatus.FAILED,
                CampaignStatus.STOPPED,
            )
            placeholders = ", ".join("?" for _ in terminal_states)
            query += f" WHERE status IN ({placeholders})"
            params = tuple(s.value for s in terminal_states)

        query += " ORDER BY created_at DESC LIMIT ?"
        params += (limit,)

        with self.db.connect() as conn:
            rows = conn.execute(query, params).fetchall()

        return [self.db.row_to_dict(r) for r in rows]

    def get_campaign(self, campaign_id: str) -> dict[str, Any]:
        campaign = self._row_campaign(campaign_id)
        latest_run = self._latest_run(campaign_id)
        return {
            "campaign": campaign,
            "latest_run": latest_run,
        }

    def start_campaign(self, campaign_id: str, requested_by: str) -> dict[str, Any]:
        with self._lock:
            campaign = self._row_campaign(campaign_id)
            current_status = CampaignStatus(campaign["status"])
            if current_status in {CampaignStatus.STARTING, CampaignStatus.RUNNING}:
                return self.get_campaign(campaign_id)

            if current_status == CampaignStatus.STOPPING:
                raise ValidationError("campaign is stopping; retry later")

            # Compose service names are unique per project, so only one active run per target.
            with self.db.connect() as conn:
                active = conn.execute(
                    """
                    SELECT id FROM campaigns
                    WHERE target_name = ?
                      AND status IN (?, ?, ?)
                      AND id != ?
                    LIMIT 1
                    """,
                    (
                        campaign["target_name"],
                        CampaignStatus.STARTING.value,
                        CampaignStatus.RUNNING.value,
                        CampaignStatus.STOPPING.value,
                        campaign_id,
                    ),
                ).fetchone()
                if active:
                    raise ValidationError(
                        f"target {campaign['target_name']} already has an active campaign"
                    )

                self._transition(
                    conn,
                    campaign_id,
                    CampaignStatus.STARTING,
                    reason="start_requested",
                    triggered_by=requested_by,
                    last_error=None,
                )

            try:
                container_id = self.runner.start_target(campaign["target_name"])
            except RunnerError as exc:
                with self.db.connect() as conn:
                    self._transition(
                        conn,
                        campaign_id,
                        CampaignStatus.FAILED,
                        reason="start_failed",
                        triggered_by="runner",
                        last_error=str(exc),
                    )
                return self.get_campaign(campaign_id)

            with self.db.connect() as conn:
                attempt_row = conn.execute(
                    "SELECT COALESCE(MAX(attempt), 0) AS max_attempt FROM runs WHERE campaign_id = ?",
                    (campaign_id,),
                ).fetchone()
                attempt = int(attempt_row["max_attempt"]) + 1
                now = utc_now_iso()
                run_id = str(uuid.uuid4())
                conn.execute(
                    """
                    INSERT INTO runs(id, campaign_id, attempt, container_id, started_at, ended_at, exit_code, stop_reason)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (run_id, campaign_id, attempt, container_id, now, None, None, None),
                )
                self._transition(
                    conn,
                    campaign_id,
                    CampaignStatus.RUNNING,
                    reason="container_started",
                    triggered_by="runner",
                    last_error=None,
                )

            return self.get_campaign(campaign_id)

    def stop_campaign(self, campaign_id: str, requested_by: str) -> dict[str, Any]:
        with self._lock:
            campaign = self._row_campaign(campaign_id)
            status = CampaignStatus(campaign["status"])
            if status in {
                CampaignStatus.REQUESTED,
                CampaignStatus.SUCCEEDED,
                CampaignStatus.FAILED,
                CampaignStatus.STOPPED,
            }:
                return self.get_campaign(campaign_id)

            if status == CampaignStatus.STOPPING:
                return self.get_campaign(campaign_id)

            with self.db.connect() as conn:
                self._transition(
                    conn,
                    campaign_id,
                    CampaignStatus.STOPPING,
                    reason="stop_requested",
                    triggered_by=requested_by,
                    last_error=campaign["last_error"],
                )

            try:
                self.runner.stop_target(campaign["target_name"])
            except RunnerError as exc:
                with self.db.connect() as conn:
                    self._transition(
                        conn,
                        campaign_id,
                        CampaignStatus.FAILED,
                        reason="stop_failed",
                        triggered_by="runner",
                        last_error=str(exc),
                    )
                return self.get_campaign(campaign_id)

            with self.db.connect() as conn:
                now = utc_now_iso()
                conn.execute(
                    """
                    UPDATE runs
                    SET ended_at = COALESCE(ended_at, ?), stop_reason = COALESCE(stop_reason, ?)
                    WHERE id = (
                        SELECT id FROM runs WHERE campaign_id = ? ORDER BY attempt DESC LIMIT 1
                    )
                    """,
                    (now, "user_stop", campaign_id),
                )
                self._transition(
                    conn,
                    campaign_id,
                    CampaignStatus.STOPPED,
                    reason="container_stopped",
                    triggered_by="runner",
                    last_error=campaign["last_error"],
                )

            return self.get_campaign(campaign_id)

    def restart_campaign(self, campaign_id: str, requested_by: str) -> dict[str, Any]:
        campaign = self._row_campaign(campaign_id)
        if CampaignStatus(campaign["status"]) in {
            CampaignStatus.RUNNING,
            CampaignStatus.STARTING,
            CampaignStatus.STOPPING,
        }:
            self.stop_campaign(campaign_id, requested_by)
        return self.start_campaign(campaign_id, requested_by)

    def list_events(self, campaign_id: str) -> list[dict[str, Any]]:
        self._row_campaign(campaign_id)
        with self.db.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM transition_events
                WHERE campaign_id = ?
                ORDER BY id ASC
                """,
                (campaign_id,),
            ).fetchall()
        return [self.db.row_to_dict(r) for r in rows]

    def reconcile(self) -> None:
        with self._lock:
            with self.db.connect() as conn:
                rows = conn.execute(
                    """
                    SELECT c.*, r.id AS run_id, r.container_id, r.attempt
                    FROM campaigns c
                    LEFT JOIN runs r ON r.id = (
                        SELECT id FROM runs WHERE campaign_id = c.id ORDER BY attempt DESC LIMIT 1
                    )
                    WHERE c.status = ?
                    """,
                    (CampaignStatus.RUNNING.value,),
                ).fetchall()

                for row in rows:
                    campaign = self.db.row_to_dict(row)
                    container_id = campaign.get("container_id")
                    if not container_id:
                        continue

                    try:
                        state = self.runner.inspect_container_state(container_id)
                    except RunnerError:
                        continue

                    if state.running:
                        continue

                    now = utc_now_iso()
                    conn.execute(
                        """
                        UPDATE runs
                        SET ended_at = COALESCE(ended_at, ?), exit_code = ?
                        WHERE id = ?
                        """,
                        (now, state.exit_code, campaign["run_id"]),
                    )

                    if state.exit_code == 0:
                        self._transition(
                            conn,
                            campaign["id"],
                            CampaignStatus.SUCCEEDED,
                            reason="container_exited_zero",
                            triggered_by="reconcile",
                            last_error=campaign["last_error"],
                        )
                        continue

                    self._transition(
                        conn,
                        campaign["id"],
                        CampaignStatus.FAILED,
                        reason="container_exited_nonzero",
                        triggered_by="reconcile",
                        last_error=f"container exit code {state.exit_code}",
                    )

                    policy = RestartPolicy(campaign["restart_policy"])
                    restart_attempts = int(campaign["restart_attempts"])
                    max_restarts = int(campaign["max_restarts"])
                    if policy != RestartPolicy.ON_FAILURE or restart_attempts >= max_restarts:
                        continue

                    conn.execute(
                        """
                        UPDATE campaigns
                        SET restart_attempts = restart_attempts + 1
                        WHERE id = ?
                        """,
                        (campaign["id"],),
                    )

                    # Transition to STARTING happens before launching to keep persisted intent.
                    self._transition(
                        conn,
                        campaign["id"],
                        CampaignStatus.STARTING,
                        reason="auto_restart_requested",
                        triggered_by="reconcile",
                        last_error=None,
                    )

                    try:
                        new_container_id = self.runner.start_target(campaign["target_name"])
                    except RunnerError as exc:
                        self._transition(
                            conn,
                            campaign["id"],
                            CampaignStatus.FAILED,
                            reason="auto_restart_failed",
                            triggered_by="reconcile",
                            last_error=str(exc),
                        )
                        continue

                    attempt = int(campaign["attempt"] or 0) + 1
                    run_id = str(uuid.uuid4())
                    conn.execute(
                        """
                        INSERT INTO runs(id, campaign_id, attempt, container_id, started_at, ended_at, exit_code, stop_reason)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (run_id, campaign["id"], attempt, new_container_id, now, None, None, "auto_restart"),
                    )
                    self._transition(
                        conn,
                        campaign["id"],
                        CampaignStatus.RUNNING,
                        reason="auto_restart_started",
                        triggered_by="reconcile",
                        last_error=None,
                    )

    @staticmethod
    def parse_dt(value: str | None) -> datetime | None:
        if value is None:
            return None
        return datetime.fromisoformat(value)
