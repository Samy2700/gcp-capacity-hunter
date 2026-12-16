from typing import Literal, Optional
from pydantic import BaseModel, Field


class HuntRequest(BaseModel):
    project_id: str = Field(default="")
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
    resource_kind: Literal["VM_INSTANCE", "RESERVATION"] = "VM_INSTANCE"


class DeclineRequestInput(BaseModel):
    reason: str = Field(default="", max_length=300)


class AllowedUserInput(BaseModel):
    email: str = Field(..., min_length=3, max_length=254)
