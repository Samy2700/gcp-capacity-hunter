from dataclasses import dataclass, field
import math
from typing import Literal

ResourceCategory = Literal["GPU", "TPU", "CPU_MEM"]


@dataclass(frozen=True)
class MachineShape:
    """Resolved GCP Compute Engine or Cloud TPU shape for a requested unit count."""

    machine_type: str
    gpus_per_vm: int
    vm_count: int
    total_gpus: int
    attach_guest_accelerators: bool
    sizing_note: str | None = None
    vcpus_per_vm: int = 0
    ram_gb_per_vm: int = 0
    tpu_topology: str | None = None
    resource_category: ResourceCategory = "GPU"


@dataclass(frozen=True)
class GPUSpec:
    """
    Unified compute resource specification covering:
    - NVIDIA GPUs (B200, H200, H100 Mega, H100, A100, L4, T4)
    - Cloud TPUs (v6e Trillium, v5e, v5p)
    - Large CPU / High-Memory VM shapes (C4, C3, M3, N4)
    """

    slug: str
    display_name: str
    machine_series: str
    default_machine_type: str
    machine_types_by_gpu_count: dict[int, str]
    vram_gb: int  # Per-GPU VRAM, per-TPU-chip HBM, or per-VM RAM (GB) for CPU_MEM
    od_quota_metric: str
    spot_quota_metric: str
    hourly_ondemand_usd: float  # Static fallback rate per unit (GPU, TPU chip, or VM)
    hourly_spot_usd: float
    fallbacks: tuple[str, ...]
    attach_guest_accelerators: bool = False
    supports_calendar_mode: bool = False
    resource_category: ResourceCategory = "GPU"
    # Maps machine_type -> (vcpus_per_vm, ram_gb_per_vm) for full vCPU + RAM billing accuracy
    machine_specs_by_type: dict[str, tuple[int, int]] = field(default_factory=dict)
    # TPU-specific metadata
    tpu_topologies: dict[int, str] = field(default_factory=dict)
    tpu_runtime_version: str = ""
    supported_zones: tuple[str, ...] = ()
    # Quota units consumed per requested unit (e.g., 96 vCPUs per c4-highmem-96 VM)
    quota_units_per_vm: int = 0
    # Cloud Billing SKU matcher hints (family / description keywords)
    billing_accelerator_keywords: tuple[str, ...] = ()
    billing_vcpu_keywords: tuple[str, ...] = ()
    billing_ram_keywords: tuple[str, ...] = ()


def resolve_machine_shape(spec: GPUSpec, gpu_count: int) -> MachineShape:
    """Maps a requested GPU count, TPU chip count, or CPU VM count to the exact GCP shape."""
    if gpu_count < 1:
        raise ValueError("gpu_count must be at least 1.")

    supported = sorted(spec.machine_types_by_gpu_count.keys())
    max_per_vm = supported[-1]

    if gpu_count <= max_per_vm:
        chosen_units = next(c for c in supported if c >= gpu_count)
        machine_type = spec.machine_types_by_gpu_count[chosen_units]
        note: str | None = None
        if chosen_units != gpu_count:
            unit_label = (
                "TPU chips"
                if spec.resource_category == "TPU"
                else ("VMs" if spec.resource_category == "CPU_MEM" else "GPUs")
            )
            if len(supported) == 1:
                note = (
                    f"{spec.display_name} is only offered in {chosen_units}-{unit_label} nodes "
                    f"({machine_type}); sized to {chosen_units} {unit_label}."
                )
            else:
                note = (
                    f"Rounded up from {gpu_count} to {chosen_units} {unit_label} "
                    f"(smallest valid {spec.machine_series} shape >= {gpu_count}: {machine_type})."
                )
        vcpus, ram_gb = spec.machine_specs_by_type.get(machine_type, (0, 0))
        return MachineShape(
            machine_type=machine_type,
            gpus_per_vm=chosen_units,
            vm_count=1,
            total_gpus=chosen_units,
            attach_guest_accelerators=spec.attach_guest_accelerators,
            sizing_note=note,
            vcpus_per_vm=vcpus,
            ram_gb_per_vm=ram_gb,
            tpu_topology=spec.tpu_topologies.get(chosen_units),
            resource_category=spec.resource_category,
        )

    vm_count = math.ceil(gpu_count / max_per_vm)
    total_units = vm_count * max_per_vm
    machine_type = spec.machine_types_by_gpu_count[max_per_vm]
    vcpus, ram_gb = spec.machine_specs_by_type.get(machine_type, (0, 0))
    if spec.resource_category == "CPU_MEM":
        note = f"Sized to {vm_count}x {machine_type} VMs ({vm_count * vcpus} vCPUs, {vm_count * ram_gb} GB RAM total)."
    elif spec.resource_category == "TPU":
        note = (
            f"Requires {vm_count}x {machine_type} slices ({total_units} total TPU chips; "
            f"max {max_per_vm} chips per single slice in catalog)."
        )
    else:
        note = (
            f"Requires {vm_count}x {machine_type} nodes ({total_units} total GPUs; "
            f"max {max_per_vm} GPUs per single VM)."
        )
    return MachineShape(
        machine_type=machine_type,
        gpus_per_vm=max_per_vm,
        vm_count=vm_count,
        total_gpus=total_units,
        attach_guest_accelerators=spec.attach_guest_accelerators,
        sizing_note=note,
        vcpus_per_vm=vcpus,
        ram_gb_per_vm=ram_gb,
        tpu_topology=spec.tpu_topologies.get(max_per_vm),
        resource_category=spec.resource_category,
    )


GPU_CATALOG: dict[str, GPUSpec] = {
    # ------------------------------------------------------------------
    # NVIDIA GPUs (Next-Gen + Core)
    # ------------------------------------------------------------------
    "nvidia-b200": GPUSpec(
        slug="nvidia-b200",
        display_name="NVIDIA B200 (180GB)",
        machine_series="a4-highgpu",
        default_machine_type="a4-highgpu-8g",
        machine_types_by_gpu_count={
            8: "a4-highgpu-8g",
        },
        machine_specs_by_type={
            "a4-highgpu-8g": (224, 3968),
        },
        vram_gb=180,
        od_quota_metric="NVIDIA_B200_GPUS",
        spot_quota_metric="PREEMPTIBLE_NVIDIA_B200_GPUS",
        hourly_ondemand_usd=14.50,
        hourly_spot_usd=5.80,
        fallbacks=("nvidia-h200-141gb", "nvidia-h100-mega-80gb", "tpu-v5p"),
        supports_calendar_mode=True,
        resource_category="GPU",
        billing_accelerator_keywords=("nvidia b200", "b200 gpu"),
        billing_vcpu_keywords=("a4", "core"),
        billing_ram_keywords=("a4", "ram"),
    ),
    "nvidia-h200-141gb": GPUSpec(
        slug="nvidia-h200-141gb",
        display_name="NVIDIA H200 (141GB)",
        machine_series="a3-ultragpu",
        default_machine_type="a3-ultragpu-8g",
        machine_types_by_gpu_count={
            8: "a3-ultragpu-8g",
        },
        machine_specs_by_type={
            "a3-ultragpu-8g": (224, 2952),
        },
        vram_gb=141,
        od_quota_metric="NVIDIA_H200_GPUS",
        spot_quota_metric="PREEMPTIBLE_NVIDIA_H200_GPUS",
        hourly_ondemand_usd=10.50,
        hourly_spot_usd=4.20,
        fallbacks=("nvidia-h100-mega-80gb", "nvidia-h100-80gb", "tpu-v6e-trillium"),
        supports_calendar_mode=True,
        resource_category="GPU",
        billing_accelerator_keywords=("nvidia h200", "h200 141gb"),
        billing_vcpu_keywords=("a3 ultra", "core"),
        billing_ram_keywords=("a3 ultra", "ram"),
    ),
    "nvidia-h100-mega-80gb": GPUSpec(
        slug="nvidia-h100-mega-80gb",
        display_name="NVIDIA H100 Mega (80GB)",
        machine_series="a3-megagpu",
        default_machine_type="a3-megagpu-8g",
        machine_types_by_gpu_count={
            8: "a3-megagpu-8g",
        },
        machine_specs_by_type={
            "a3-megagpu-8g": (208, 1872),
        },
        vram_gb=80,
        od_quota_metric="NVIDIA_H100_MEGA_GPUS",
        spot_quota_metric="PREEMPTIBLE_NVIDIA_H100_MEGA_GPUS",
        hourly_ondemand_usd=9.60,
        hourly_spot_usd=3.84,
        fallbacks=("nvidia-h100-80gb", "nvidia-h200-141gb", "tpu-v6e-trillium"),
        supports_calendar_mode=True,
        resource_category="GPU",
        billing_accelerator_keywords=("h100 mega", "h100 80gb"),
        billing_vcpu_keywords=("a3 mega", "core"),
        billing_ram_keywords=("a3 mega", "ram"),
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
        machine_specs_by_type={
            "a3-highgpu-1g": (26, 234),
            "a3-highgpu-2g": (52, 468),
            "a3-highgpu-4g": (104, 936),
            "a3-highgpu-8g": (208, 1872),
        },
        vram_gb=80,
        od_quota_metric="NVIDIA_H100_GPUS",
        spot_quota_metric="PREEMPTIBLE_NVIDIA_H100_GPUS",
        hourly_ondemand_usd=8.85,
        hourly_spot_usd=3.54,
        fallbacks=("nvidia-h100-mega-80gb", "nvidia-a100-80gb", "tpu-v6e-trillium"),
        supports_calendar_mode=True,
        resource_category="GPU",
        billing_accelerator_keywords=("nvidia h100 80gb", "h100 80gb gpu"),
        billing_vcpu_keywords=("a3", "core"),
        billing_ram_keywords=("a3", "ram"),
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
        machine_specs_by_type={
            "a2-ultragpu-1g": (12, 170),
            "a2-ultragpu-2g": (24, 340),
            "a2-ultragpu-4g": (48, 680),
            "a2-ultragpu-8g": (96, 1360),
        },
        vram_gb=80,
        od_quota_metric="NVIDIA_A100_80GB_GPUS",
        spot_quota_metric="PREEMPTIBLE_NVIDIA_A100_80GB_GPUS",
        hourly_ondemand_usd=5.07,
        hourly_spot_usd=1.85,
        fallbacks=("nvidia-h100-80gb", "nvidia-tesla-a100", "tpu-v6e-trillium"),
        resource_category="GPU",
        billing_accelerator_keywords=("a100 80gb", "nvidia tesla a100 80gb"),
        billing_vcpu_keywords=("a2", "core"),
        billing_ram_keywords=("a2", "ram"),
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
        machine_specs_by_type={
            "a2-highgpu-1g": (12, 85),
            "a2-highgpu-2g": (24, 170),
            "a2-highgpu-4g": (48, 340),
            "a2-highgpu-8g": (96, 680),
            "a2-megagpu-16g": (96, 1360),
        },
        vram_gb=40,
        od_quota_metric="NVIDIA_A100_GPUS",
        spot_quota_metric="PREEMPTIBLE_NVIDIA_A100_GPUS",
        hourly_ondemand_usd=3.67,
        hourly_spot_usd=1.28,
        fallbacks=("nvidia-l4", "nvidia-a100-80gb", "tpu-v5e"),
        resource_category="GPU",
        billing_accelerator_keywords=("tesla a100 gpu", "a100 gpu"),
        billing_vcpu_keywords=("a2", "core"),
        billing_ram_keywords=("a2", "ram"),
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
        machine_specs_by_type={
            "g2-standard-4": (4, 16),
            "g2-standard-24": (24, 96),
            "g2-standard-48": (48, 192),
            "g2-standard-96": (96, 384),
        },
        vram_gb=24,
        od_quota_metric="NVIDIA_L4_GPUS",
        spot_quota_metric="PREEMPTIBLE_NVIDIA_L4_GPUS",
        hourly_ondemand_usd=0.81,
        hourly_spot_usd=0.29,
        fallbacks=("nvidia-tesla-t4", "nvidia-tesla-a100", "tpu-v5e"),
        resource_category="GPU",
        billing_accelerator_keywords=("nvidia l4 gpu", "l4 gpu"),
        billing_vcpu_keywords=("g2", "core"),
        billing_ram_keywords=("g2", "ram"),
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
        machine_specs_by_type={
            "n1-standard-4": (4, 15),
            "n1-standard-8": (8, 30),
            "n1-standard-16": (16, 60),
        },
        vram_gb=16,
        od_quota_metric="NVIDIA_T4_GPUS",
        spot_quota_metric="PREEMPTIBLE_NVIDIA_T4_GPUS",
        hourly_ondemand_usd=0.35,
        hourly_spot_usd=0.11,
        fallbacks=("nvidia-l4",),
        attach_guest_accelerators=True,
        resource_category="GPU",
        billing_accelerator_keywords=("tesla t4 gpu", "t4 gpu"),
        billing_vcpu_keywords=("n1 predefined", "core"),
        billing_ram_keywords=("n1 predefined", "ram"),
    ),
    # ------------------------------------------------------------------
    # Google Cloud TPUs (v6e Trillium, v5e, v5p)
    # ------------------------------------------------------------------
    "tpu-v6e-trillium": GPUSpec(
        slug="tpu-v6e-trillium",
        display_name="Cloud TPU v6e Trillium (32GB HBM/chip)",
        machine_series="v6e",
        default_machine_type="v6e-8",
        machine_types_by_gpu_count={
            1: "v6e-1",
            4: "v6e-4",
            8: "v6e-8",
            16: "v6e-16",
            32: "v6e-32",
            64: "v6e-64",
        },
        tpu_topologies={
            1: "1x1",
            4: "2x2",
            8: "2x4",
            16: "4x4",
            32: "4x8",
            64: "8x8",
        },
        tpu_runtime_version="v2-alpha-tpuv6e",
        supported_zones=(
            "us-east1-d",
            "us-east5-b",
            "us-central1-b",
            "europe-west4-a",
            "asia-northeast1-b",
        ),
        vram_gb=32,
        od_quota_metric="TPU_V6E_CHIPS",
        spot_quota_metric="PREEMPTIBLE_TPU_V6E_CHIPS",
        hourly_ondemand_usd=2.70,
        hourly_spot_usd=0.81,
        fallbacks=("tpu-v5e", "nvidia-h100-80gb", "tpu-v5p"),
        supports_calendar_mode=True,
        resource_category="TPU",
        billing_accelerator_keywords=("tpu v6e", "v6e"),
    ),
    "tpu-v5e": GPUSpec(
        slug="tpu-v5e",
        display_name="Cloud TPU v5e (16GB HBM/chip)",
        machine_series="v5litepod",
        default_machine_type="v5litepod-8",
        machine_types_by_gpu_count={
            1: "v5litepod-1",
            4: "v5litepod-4",
            8: "v5litepod-8",
            16: "v5litepod-16",
            32: "v5litepod-32",
            64: "v5litepod-64",
        },
        tpu_topologies={
            1: "1x1",
            4: "2x2",
            8: "2x4",
            16: "4x4",
            32: "4x8",
            64: "8x8",
        },
        tpu_runtime_version="v2-alpha-tpuv5-lite",
        supported_zones=(
            "us-west1-c",
            "us-west4-a",
            "us-central1-a",
            "us-south1-a",
            "europe-west4-b",
            "asia-east1-c",
        ),
        vram_gb=16,
        od_quota_metric="TPU_V5E_CHIPS",
        spot_quota_metric="PREEMPTIBLE_TPU_V5E_CHIPS",
        hourly_ondemand_usd=1.20,
        hourly_spot_usd=0.36,
        fallbacks=("tpu-v6e-trillium", "nvidia-l4", "nvidia-a100-80gb"),
        supports_calendar_mode=False,
        resource_category="TPU",
        billing_accelerator_keywords=("tpu v5e", "v5litepod", "v5e"),
    ),
    "tpu-v5p": GPUSpec(
        slug="tpu-v5p",
        display_name="Cloud TPU v5p (95GB HBM/chip)",
        machine_series="v5p",
        default_machine_type="v5p-8",
        machine_types_by_gpu_count={
            8: "v5p-8",
            16: "v5p-16",
            32: "v5p-32",
            64: "v5p-64",
        },
        tpu_topologies={
            8: "2x2x1",
            16: "2x2x2",
            32: "2x4x2",
            64: "4x4x2",
        },
        tpu_runtime_version="v2-alpha-tpuv5",
        supported_zones=(
            "us-east5-a",
            "us-central1-a",
            "europe-west4-b",
        ),
        vram_gb=95,
        od_quota_metric="TPU_V5P_CHIPS",
        spot_quota_metric="PREEMPTIBLE_TPU_V5P_CHIPS",
        hourly_ondemand_usd=4.20,
        hourly_spot_usd=1.26,
        fallbacks=("tpu-v6e-trillium", "nvidia-h200-141gb", "nvidia-h100-80gb"),
        supports_calendar_mode=True,
        resource_category="TPU",
        billing_accelerator_keywords=("tpu v5p", "v5p"),
    ),
    # ------------------------------------------------------------------
    # Large CPU & High-Memory Enterprise Shapes (SAP / Analytics / Ray / CPU AI)
    # ------------------------------------------------------------------
    "c4-highmem-96": GPUSpec(
        slug="c4-highmem-96",
        display_name="C4 High-Memory (96 vCPU, 768GB RAM)",
        machine_series="c4-highmem",
        default_machine_type="c4-highmem-96",
        machine_types_by_gpu_count={1: "c4-highmem-96"},
        machine_specs_by_type={"c4-highmem-96": (96, 768)},
        vram_gb=768,
        od_quota_metric="C4_CPUS",
        spot_quota_metric="PREEMPTIBLE_CPUS",
        hourly_ondemand_usd=5.95,
        hourly_spot_usd=1.79,
        fallbacks=("n4-highmem-80", "c3-highcpu-176"),
        resource_category="CPU_MEM",
        quota_units_per_vm=96,
        billing_vcpu_keywords=("c4", "core"),
        billing_ram_keywords=("c4", "ram"),
    ),
    "c3-highcpu-176": GPUSpec(
        slug="c3-highcpu-176",
        display_name="C3 High-CPU (176 vCPU, 352GB RAM)",
        machine_series="c3-highcpu",
        default_machine_type="c3-highcpu-176",
        machine_types_by_gpu_count={1: "c3-highcpu-176"},
        machine_specs_by_type={"c3-highcpu-176": (176, 352)},
        vram_gb=352,
        od_quota_metric="C3_CPUS",
        spot_quota_metric="PREEMPTIBLE_CPUS",
        hourly_ondemand_usd=6.88,
        hourly_spot_usd=2.06,
        fallbacks=("c4-highmem-96", "n4-highmem-80"),
        resource_category="CPU_MEM",
        quota_units_per_vm=176,
        billing_vcpu_keywords=("c3", "core"),
        billing_ram_keywords=("c3", "ram"),
    ),
    "m3-ultramem-128": GPUSpec(
        slug="m3-ultramem-128",
        display_name="M3 UltraMem (128 vCPU, 3.9TB RAM)",
        machine_series="m3-ultramem",
        default_machine_type="m3-ultramem-128",
        machine_types_by_gpu_count={1: "m3-ultramem-128"},
        machine_specs_by_type={"m3-ultramem-128": (128, 3904)},
        vram_gb=3904,
        od_quota_metric="M3_CPUS",
        spot_quota_metric="M3_CPUS",
        hourly_ondemand_usd=27.95,
        hourly_spot_usd=11.18,
        fallbacks=("m3-megamem-64", "c4-highmem-96"),
        resource_category="CPU_MEM",
        quota_units_per_vm=128,
        billing_vcpu_keywords=("m3", "core"),
        billing_ram_keywords=("m3", "ram"),
    ),
    "m3-megamem-64": GPUSpec(
        slug="m3-megamem-64",
        display_name="M3 MegaMem (64 vCPU, 976GB RAM)",
        machine_series="m3-megamem",
        default_machine_type="m3-megamem-64",
        machine_types_by_gpu_count={1: "m3-megamem-64"},
        machine_specs_by_type={"m3-megamem-64": (64, 976)},
        vram_gb=976,
        od_quota_metric="M3_CPUS",
        spot_quota_metric="M3_CPUS",
        hourly_ondemand_usd=8.35,
        hourly_spot_usd=3.34,
        fallbacks=("c4-highmem-96", "n4-highmem-80"),
        resource_category="CPU_MEM",
        quota_units_per_vm=64,
        billing_vcpu_keywords=("m3", "core"),
        billing_ram_keywords=("m3", "ram"),
    ),
    "n4-highmem-80": GPUSpec(
        slug="n4-highmem-80",
        display_name="N4 High-Memory (80 vCPU, 640GB RAM)",
        machine_series="n4-highmem",
        default_machine_type="n4-highmem-80",
        machine_types_by_gpu_count={1: "n4-highmem-80"},
        machine_specs_by_type={"n4-highmem-80": (80, 640)},
        vram_gb=640,
        od_quota_metric="N4_CPUS",
        spot_quota_metric="PREEMPTIBLE_CPUS",
        hourly_ondemand_usd=4.48,
        hourly_spot_usd=1.34,
        fallbacks=("c4-highmem-96", "c3-highcpu-176"),
        resource_category="CPU_MEM",
        quota_units_per_vm=80,
        billing_vcpu_keywords=("n4", "core"),
        billing_ram_keywords=("n4", "ram"),
    ),
}

# Canonical alias reflecting GPUs + Cloud TPUs + Large CPU/RAM shapes
RESOURCE_CATALOG: dict[str, GPUSpec] = GPU_CATALOG


def list_catalog_by_category(category: ResourceCategory | None = None) -> dict[str, GPUSpec]:
    if category is None:
        return dict(GPU_CATALOG)
    return {k: v for k, v in GPU_CATALOG.items() if v.resource_category == category}


GEO_PREFIXES: dict[str, tuple[str, ...]] = {
    "EU": ("europe-",),
    "US": ("us-",),
    "APAC": ("asia-", "australia-"),
    "GLOBAL": ("us-", "europe-", "asia-", "australia-", "southamerica-", "northamerica-", "me-"),
}
