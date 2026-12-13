from dataclasses import dataclass
import math


@dataclass(frozen=True)
class MachineShape:
    """Resolved GCP Compute Engine machine shape for a requested GPU count."""

    machine_type: str
    gpus_per_vm: int
    vm_count: int
    total_gpus: int
    attach_guest_accelerators: bool
    sizing_note: str | None = None


@dataclass(frozen=True)
class GPUSpec:
    slug: str
    display_name: str
    machine_series: str
    default_machine_type: str
    machine_types_by_gpu_count: dict[int, str]
    vram_gb: int
    od_quota_metric: str
    spot_quota_metric: str
    hourly_ondemand_usd: float
    hourly_spot_usd: float
    fallbacks: tuple[str, ...]
    attach_guest_accelerators: bool = False
    supports_calendar_mode: bool = False


def resolve_machine_shape(spec: GPUSpec, gpu_count: int) -> MachineShape:
    """Maps a requested GPU count to the exact GCP machine type and VM count."""
    if gpu_count < 1:
        raise ValueError("gpu_count must be at least 1.")

    supported = sorted(spec.machine_types_by_gpu_count.keys())
    max_per_vm = supported[-1]

    if gpu_count <= max_per_vm:
        chosen_gpus = next(c for c in supported if c >= gpu_count)
        machine_type = spec.machine_types_by_gpu_count[chosen_gpus]
        note: str | None = None
        if chosen_gpus != gpu_count:
            if len(supported) == 1:
                note = (
                    f"{spec.display_name} is only offered in {chosen_gpus}-GPU nodes "
                    f"({machine_type}); sized to {chosen_gpus} GPUs."
                )
            else:
                note = (
                    f"Rounded up from {gpu_count} to {chosen_gpus} GPUs "
                    f"(smallest valid {spec.machine_series} shape >= {gpu_count}: {machine_type})."
                )
        return MachineShape(
            machine_type=machine_type,
            gpus_per_vm=chosen_gpus,
            vm_count=1,
            total_gpus=chosen_gpus,
            attach_guest_accelerators=spec.attach_guest_accelerators,
            sizing_note=note,
        )

    vm_count = math.ceil(gpu_count / max_per_vm)
    total_gpus = vm_count * max_per_vm
    machine_type = spec.machine_types_by_gpu_count[max_per_vm]
    note = (
        f"Requires {vm_count}x {machine_type} nodes ({total_gpus} total GPUs; "
        f"max {max_per_vm} GPUs per single VM)."
    )
    return MachineShape(
        machine_type=machine_type,
        gpus_per_vm=max_per_vm,
        vm_count=vm_count,
        total_gpus=total_gpus,
        attach_guest_accelerators=spec.attach_guest_accelerators,
        sizing_note=note,
    )


GPU_CATALOG: dict[str, GPUSpec] = {
    "nvidia-b200": GPUSpec(
        slug="nvidia-b200",
        display_name="NVIDIA B200 (180GB)",
        machine_series="a4-highgpu",
        default_machine_type="a4-highgpu-8g",
        machine_types_by_gpu_count={
            8: "a4-highgpu-8g",
        },
        vram_gb=180,
        od_quota_metric="NVIDIA_B200_GPUS",
        spot_quota_metric="PREEMPTIBLE_NVIDIA_B200_GPUS",
        hourly_ondemand_usd=14.50,
        hourly_spot_usd=5.80,
        fallbacks=("nvidia-h200-141gb", "nvidia-h100-mega-80gb", "nvidia-h100-80gb"),
        supports_calendar_mode=True,
    ),
    "nvidia-h200-141gb": GPUSpec(
        slug="nvidia-h200-141gb",
        display_name="NVIDIA H200 (141GB)",
        machine_series="a3-ultragpu",
        default_machine_type="a3-ultragpu-8g",
        machine_types_by_gpu_count={
            8: "a3-ultragpu-8g",
        },
        vram_gb=141,
        od_quota_metric="NVIDIA_H200_GPUS",
        spot_quota_metric="PREEMPTIBLE_NVIDIA_H200_GPUS",
        hourly_ondemand_usd=10.50,
        hourly_spot_usd=4.20,
        fallbacks=("nvidia-h100-mega-80gb", "nvidia-h100-80gb", "nvidia-b200"),
        supports_calendar_mode=True,
    ),
    "nvidia-h100-mega-80gb": GPUSpec(
        slug="nvidia-h100-mega-80gb",
        display_name="NVIDIA H100 Mega (80GB)",
        machine_series="a3-megagpu",
        default_machine_type="a3-megagpu-8g",
        machine_types_by_gpu_count={
            8: "a3-megagpu-8g",
        },
        vram_gb=80,
        od_quota_metric="NVIDIA_H100_MEGA_GPUS",
        spot_quota_metric="PREEMPTIBLE_NVIDIA_H100_MEGA_GPUS",
        hourly_ondemand_usd=9.60,
        hourly_spot_usd=3.84,
        fallbacks=("nvidia-h100-80gb", "nvidia-h200-141gb", "nvidia-a100-80gb"),
        supports_calendar_mode=True,
    ),
    "nvidia-h100-80gb": GPUSpec(
        slug="nvidia-h100-80gb",
        display_name="NVIDIA H100 (80GB)",
        machine_series="a3-highgpu",
        default_machine_type="a3-highgpu-8g",
        machine_types_by_gpu_count={
            1: "a3-highgpu-1g",
            2: "a3-highgpu-2g",
            4: "a3-highgpu-4g",
            8: "a3-highgpu-8g",
        },
        vram_gb=80,
        od_quota_metric="NVIDIA_H100_GPUS",
        spot_quota_metric="PREEMPTIBLE_NVIDIA_H100_GPUS",
        hourly_ondemand_usd=8.85,
        hourly_spot_usd=3.54,
        fallbacks=("nvidia-h100-mega-80gb", "nvidia-a100-80gb", "nvidia-l4"),
        supports_calendar_mode=True,
    ),
    "nvidia-a100-80gb": GPUSpec(
        slug="nvidia-a100-80gb",
        display_name="NVIDIA A100 (80GB)",
        machine_series="a2-ultragpu",
        default_machine_type="a2-ultragpu-1g",
        machine_types_by_gpu_count={
            1: "a2-ultragpu-1g",
            2: "a2-ultragpu-2g",
            4: "a2-ultragpu-4g",
            8: "a2-ultragpu-8g",
        },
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
        machine_types_by_gpu_count={
            1: "a2-highgpu-1g",
            2: "a2-highgpu-2g",
            4: "a2-highgpu-4g",
            8: "a2-highgpu-8g",
            16: "a2-megagpu-16g",
        },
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
        machine_types_by_gpu_count={
            1: "g2-standard-4",
            2: "g2-standard-24",
            4: "g2-standard-48",
            8: "g2-standard-96",
        },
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
        machine_types_by_gpu_count={
            1: "n1-standard-4",
            2: "n1-standard-8",
            4: "n1-standard-16",
        },
        vram_gb=16,
        od_quota_metric="NVIDIA_T4_GPUS",
        spot_quota_metric="PREEMPTIBLE_NVIDIA_T4_GPUS",
        hourly_ondemand_usd=0.35,
        hourly_spot_usd=0.11,
        fallbacks=("nvidia-l4",),
        attach_guest_accelerators=True,
    ),
}

GEO_PREFIXES: dict[str, tuple[str, ...]] = {
    "EU": ("europe-",),
    "US": ("us-",),
    "APAC": ("asia-", "australia-"),
    "GLOBAL": ("us-", "europe-", "asia-", "australia-", "southamerica-", "northamerica-", "me-"),
}
