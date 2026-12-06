from typing import Literal, Optional
from pydantic import BaseModel, Field


class HuntRequest(BaseModel):
    project_id: str = Field(..., min_length=1)
    gpu_type: str = Field(default="nvidia-h100-80gb")
    gpu_count: int = Field(default=8, ge=1)
    consumption_model: Literal["ANY", "ON_DEMAND", "SPOT", "DWS_FLEX_START", "RESERVATION"] = "ANY"
    geo_constraint: Literal["EU", "US", "APAC", "GLOBAL"] = "GLOBAL"
    allow_fallback: bool = True
    gcs_bucket_region: Optional[str] = None


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1)
    project_id: str = Field(default="")
    history: list[dict] = Field(default_factory=list)


class ProposeRequestInput(BaseModel):
    project_id: str = Field(..., min_length=1)
    zone: str = Field(..., min_length=1)
    gpu_type: str = Field(..., min_length=1)
    gpu_count: int = Field(default=1, ge=1)
    provisioning_model: Literal["ON_DEMAND", "SPOT", "DWS_FLEX_START"] = "DWS_FLEX_START"
    resource_kind: Literal["VM_INSTANCE", "RESERVATION"] = "VM_INSTANCE"
