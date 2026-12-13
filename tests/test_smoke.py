from fastapi.testclient import TestClient

from gpu_hunter_mcp.catalog import GPU_CATALOG, resolve_machine_shape
from gpu_hunter_mcp.provisioner import build_instance_payload, build_reservation_payload
from gpu_hunter_mcp.web_app import app


def test_catalog_contains_core_and_nextgen_gpus() -> None:
    for slug in (
        "nvidia-b200",
        "nvidia-h200-141gb",
        "nvidia-h100-mega-80gb",
        "nvidia-h100-80gb",
        "nvidia-a100-80gb",
        "nvidia-tesla-a100",
        "nvidia-l4",
        "nvidia-tesla-t4",
    ):
        assert slug in GPU_CATALOG


def test_build_instance_and_reservation_payloads() -> None:
    dws = build_instance_payload("my-gcp-project", "us-central1-a", "nvidia-h100-80gb", 8, "DWS_FLEX_START")
    assert dws["machine_type"].endswith("/a3-highgpu-8g")
    assert dws["scheduling"]["provisioning_model"] == "FLEX_START"
    assert dws["scheduling"]["max_run_duration"]["seconds"] == 7 * 24 * 3600

    l4_8 = build_instance_payload("my-gcp-project", "europe-west1-b", "nvidia-l4", 8, "ON_DEMAND")
    assert l4_8["machine_type"].endswith("/g2-standard-96")

    h100_1 = build_instance_payload("my-gcp-project", "us-central1-a", "nvidia-h100-80gb", 1, "SPOT")
    assert h100_1["machine_type"].endswith("/a3-highgpu-1g")

    t4 = build_instance_payload("my-gcp-project", "us-central1-a", "nvidia-tesla-t4", 2, "SPOT")
    assert t4["machine_type"].endswith("/n1-standard-8")
    assert t4["scheduling"]["provisioning_model"] == "SPOT"
    assert t4["guest_accelerators"][0]["accelerator_count"] == 2

    res = build_reservation_payload("asia-east1-a", "nvidia-l4", 1)
    assert res["specific_reservation_required"] is True
    assert res["specific_reservation"]["count"] == 1
    assert res["specific_reservation"]["instance_properties"]["machine_type"] == "g2-standard-4"

    b200_res = build_reservation_payload("us-central1-b", "nvidia-b200", 16)
    assert b200_res["specific_reservation"]["count"] == 2
    assert b200_res["specific_reservation"]["instance_properties"]["machine_type"] == "a4-highgpu-8g"

    shape_b200 = resolve_machine_shape(GPU_CATALOG["nvidia-b200"], 1)
    assert shape_b200.machine_type == "a4-highgpu-8g"
    assert shape_b200.total_gpus == 8
    assert shape_b200.sizing_note is not None


def test_ui_root_serves_rebranded_hardened_html() -> None:
    client = TestClient(app)
    resp = client.get("/")
    assert resp.status_code == 200
    assert "Capacity Hunter" in resp.text
    assert "Approach B" not in resp.text
    assert "1. My Proposals &amp; Approvals" in resp.text
    assert "2. GPU Capacity Hunt" in resp.text
    assert resp.text.index("1. My Proposals &amp; Approvals") < resp.text.index("2. GPU Capacity Hunt")
    assert "Live MCP Protocol Exchange" not in resp.text
    assert "Vertex AI Chat" not in resp.text
    assert "escapeHtml" in resp.text
    assert 'action="/logout"' in resp.text

    assert client.post("/api/chat", json={"message": "Find H100 GPUs"}).status_code == 404
    assert client.get("/api/mcp/tools").status_code == 404
