from typing import Literal, Optional
from pydantic import BaseModel, Field


class HuntRequest(BaseModel):
    project_id: str = Field(default="")
    project_ids: list[str] = Field(default_factory=list)
    gpu_type: str = Field(default="nvidia-h100-80gb")
    gpu_count: int = Field(default=8, ge=1)
    consumption_model: Literal["ANY", "ON_DEMAND", "SPOT", "DWS_FLEX_START", "RESERVATION"] = "ANY"
    geo_constraint: Literal["EU", "US", "APAC", "GLOBAL"] = "GLOBAL"
    allow_fallback: bool = True
    gcs_bucket_region: Optional[str] = None
    include_capacity_advice: bool = True


class CalendarCheckRequest(BaseModel):
    project_id: str = Field(default="")
    gpu_type: str = Field(default="nvidia-h100-80gb")
    gpu_count: int = Field(default=8, ge=1)
    region: Optional[str] = None
    geo_constraint: Literal["EU", "US", "APAC", "GLOBAL"] = "GLOBAL"
    min_duration_days: int = Field(default=1, ge=1, le=90)
    max_duration_days: int = Field(default=7, ge=1, le=90)
    start_window_days: int = Field(default=30, ge=1, le=90)


class ProposeRequestInput(BaseModel):
    project_id: str = Field(default="")
    zone: str = Field(..., min_length=1)
    gpu_type: str = Field(..., min_length=1)
    gpu_count: int = Field(default=1, ge=1)
    provisioning_model: Literal["ON_DEMAND", "SPOT", "DWS_FLEX_START"] = "DWS_FLEX_START"
    resource_kind: Literal["VM_INSTANCE", "RESERVATION", "TPU_QUEUED_RESOURCE", "GKE_NODE_POOL", "FUTURE_RESERVATION"] = "VM_INSTANCE"
    cluster_name: str = Field(default="ai-cluster")


class DeclineRequestInput(BaseModel):
    reason: str = Field(default="", max_length=300)


class AllowedUserInput(BaseModel):
    email: str = Field(..., min_length=3, max_length=254)


class UserRoleInput(BaseModel):
    email: str = Field(..., min_length=3, max_length=254)
    role: Literal["VIEWER", "REQUESTER", "APPROVER", "ADMIN"]


class StartBackgroundHuntInput(BaseModel):
    project_id: str = Field(default="")
    project_ids: list[str] = Field(default_factory=list)
    gpu_type: str = Field(default="nvidia-h100-80gb")
    gpu_count: int = Field(default=8, ge=1)
    consumption_model: Literal["ANY", "ON_DEMAND", "SPOT", "DWS_FLEX_START", "RESERVATION"] = "ANY"
    geo_constraint: Literal["EU", "US", "APAC", "GLOBAL"] = "GLOBAL"
    preferred_zones: list[str] = Field(default_factory=list)
    allow_fallback: bool = True
    gcs_bucket_region: Optional[str] = None
    action_mode: Literal["NOTIFY_ONLY", "NOTIFY_AND_PROPOSE", "AUTO_PROVISION"] = "NOTIFY_AND_PROPOSE"
    resource_kind: Literal["VM_INSTANCE", "RESERVATION", "TPU_QUEUED_RESOURCE", "GKE_NODE_POOL", "FUTURE_RESERVATION"] = "VM_INSTANCE"
    provisioning_model: Optional[Literal["ON_DEMAND", "SPOT", "DWS_FLEX_START"]] = None
    max_hourly_usd: Optional[float] = Field(default=None, gt=0)
    min_spot_obtainability: float = Field(default=0.4, ge=0.0, le=1.0)
    min_score: int = Field(default=40, ge=0, le=100)
    duration_days: int = Field(default=7, ge=1, le=30)
    poll_interval_minutes: int = Field(default=5, ge=5, le=1440)
    check_calendar_mode: bool = True
    calendar_min_days: int = Field(default=1, ge=1, le=90)
    calendar_max_days: int = Field(default=7, ge=1, le=90)
    calendar_start_window_days: int = Field(default=30, ge=1, le=90)
    notify_email: str = Field(default="")
    confirm_auto_provision: bool = False


class UpdateBackgroundHuntInput(BaseModel):
    action: Literal["PAUSE", "RESUME", "CANCEL"]


class TestEmailInput(BaseModel):
    to_email: str = Field(default="")


class GoogleChatWebhookInput(BaseModel):
    webhook_url: str = Field(default="", max_length=2048)
    channel: Literal["auto", "slack", "google_chat", "teams", "custom_webhook", "all"] = "auto"
    webhook_secret: str = Field(default="", max_length=512)
    send_test: bool = True
