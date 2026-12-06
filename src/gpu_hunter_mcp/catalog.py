from dataclasses import dataclass


@dataclass(frozen=True)
class GPUSpec:
    slug: str
    display_name: str
    machine_series: str
    default_machine_type: str
    vram_gb: int
    od_quota_metric: str
    spot_quota_metric: str
    hourly_ondemand_usd: float
    hourly_spot_usd: float
    fallbacks: tuple[str, ...]


GPU_CATALOG: dict[str, GPUSpec] = {
    "nvidia-h200-141gb": GPUSpec(
        slug="nvidia-h200-141gb",
        display_name="NVIDIA H200 (141GB)",
        machine_series="a3-ultragpu",
        default_machine_type="a3-ultragpu-8g",
        vram_gb=141,
        od_quota_metric="NVIDIA_H200_GPUS",
        spot_quota_metric="PREEMPTIBLE_NVIDIA_H200_GPUS",
        hourly_ondemand_usd=10.50,
        hourly_spot_usd=4.20,
        fallbacks=("nvidia-h100-80gb", "nvidia-a100-80gb"),
    ),
    "nvidia-h100-80gb": GPUSpec(
        slug="nvidia-h100-80gb",
        display_name="NVIDIA H100 (80GB)",
        machine_series="a3-highgpu",
        default_machine_type="a3-highgpu-8g",
        vram_gb=80,
        od_quota_metric="NVIDIA_H100_GPUS",
        spot_quota_metric="PREEMPTIBLE_NVIDIA_H100_GPUS",
        hourly_ondemand_usd=8.85,
        hourly_spot_usd=3.54,
        fallbacks=("nvidia-a100-80gb", "nvidia-l4"),
    ),
    "nvidia-a100-80gb": GPUSpec(
        slug="nvidia-a100-80gb",
        display_name="NVIDIA A100 (80GB)",
        machine_series="a2-ultragpu",
        default_machine_type="a2-ultragpu-1g",
        vram_gb=80,
        od_quota_metric="NVIDIA_A100_80GB_GPUS",
        spot_quota_metric="PREEMPTIBLE_NVIDIA_A100_80GB_GPUS",
        hourly_ondemand_usd=5.07,
        hourly_spot_usd=1.85,
        fallbacks=("nvidia-h100-80gb", "nvidia-tesla-a100"),
    ),
    "nvidia-tesla-a100": GPUSpec(
        slug="nvidia-tesla-a100",
        display_name="NVIDIA A100 (40GB)",
        machine_series="a2-highgpu",
        default_machine_type="a2-highgpu-1g",
        vram_gb=40,
        od_quota_metric="NVIDIA_A100_GPUS",
        spot_quota_metric="PREEMPTIBLE_NVIDIA_A100_GPUS",
        hourly_ondemand_usd=3.67,
        hourly_spot_usd=1.28,
        fallbacks=("nvidia-l4", "nvidia-a100-80gb"),
    ),
    "nvidia-l4": GPUSpec(
        slug="nvidia-l4",
        display_name="NVIDIA L4 (24GB)",
        machine_series="g2-standard",
        default_machine_type="g2-standard-4",
        vram_gb=24,
        od_quota_metric="NVIDIA_L4_GPUS",
        spot_quota_metric="PREEMPTIBLE_NVIDIA_L4_GPUS",
        hourly_ondemand_usd=0.81,
        hourly_spot_usd=0.29,
        fallbacks=("nvidia-tesla-t4", "nvidia-tesla-a100"),
    ),
    "nvidia-tesla-t4": GPUSpec(
        slug="nvidia-tesla-t4",
        display_name="NVIDIA T4 (16GB)",
        machine_series="n1-standard",
        default_machine_type="n1-standard-4",
        vram_gb=16,
        od_quota_metric="NVIDIA_T4_GPUS",
        spot_quota_metric="PREEMPTIBLE_NVIDIA_T4_GPUS",
        hourly_ondemand_usd=0.35,
        hourly_spot_usd=0.11,
        fallbacks=("nvidia-l4",),
    ),
}

GEO_PREFIXES: dict[str, tuple[str, ...]] = {
    "EU": ("europe-",),
    "US": ("us-",),
    "APAC": ("asia-", "australia-"),
    "GLOBAL": ("us-", "europe-", "asia-", "australia-", "southamerica-", "northamerica-", "me-"),
}
