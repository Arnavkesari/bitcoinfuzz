from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field


class CampaignStatus(str, Enum):
    REQUESTED = "requested"
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    STOPPED = "stopped"


class RestartPolicy(str, Enum):
    NEVER = "never"
    ON_FAILURE = "on_failure"


AllowedTransition = dict[CampaignStatus, set[CampaignStatus]]

ALLOWED_TRANSITIONS: AllowedTransition = {
    CampaignStatus.REQUESTED: {CampaignStatus.STARTING},
    CampaignStatus.STARTING: {
        CampaignStatus.RUNNING,
        CampaignStatus.FAILED,
        CampaignStatus.STOPPED,
    },
    CampaignStatus.RUNNING: {
        CampaignStatus.STOPPING,
        CampaignStatus.SUCCEEDED,
        CampaignStatus.FAILED,
        CampaignStatus.STOPPED,
    },
    CampaignStatus.STOPPING: {
        CampaignStatus.STOPPED,
        CampaignStatus.FAILED,
    },
    CampaignStatus.FAILED: {CampaignStatus.STARTING},
    CampaignStatus.SUCCEEDED: {CampaignStatus.STARTING},
    CampaignStatus.STOPPED: {CampaignStatus.STARTING},
}


ACTIVE_STATES = {
    CampaignStatus.STARTING,
    CampaignStatus.RUNNING,
    CampaignStatus.STOPPING,
}


class CampaignCreateRequest(BaseModel):
    target_name: str = Field(min_length=1)
    requested_by: str = Field(default="local-user", min_length=1)
    restart_policy: RestartPolicy = RestartPolicy.ON_FAILURE
    max_restarts: int = Field(default=1, ge=0, le=20)


class CampaignActionRequest(BaseModel):
    requested_by: str = Field(default="local-user", min_length=1)


class CampaignResponse(BaseModel):
    id: str
    target_name: str
    requested_by: str
    status: CampaignStatus
    created_at: datetime
    updated_at: datetime
    last_error: str | None
    restart_policy: RestartPolicy
    max_restarts: int
    restart_attempts: int


class RunResponse(BaseModel):
    id: str
    campaign_id: str
    attempt: int
    container_id: str | None
    started_at: datetime
    ended_at: datetime | None
    exit_code: int | None
    stop_reason: str | None


class CampaignDetailResponse(BaseModel):
    campaign: CampaignResponse
    latest_run: RunResponse | None


class TransitionEventResponse(BaseModel):
    id: int
    campaign_id: str
    from_status: CampaignStatus | None
    to_status: CampaignStatus
    reason: str
    triggered_by: str
    created_at: datetime


class CampaignListResponse(BaseModel):
    items: list[CampaignResponse]


StatusFilter = Literal["active", "recent", "all"]
