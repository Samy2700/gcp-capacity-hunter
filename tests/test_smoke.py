from fastapi.testclient import TestClient

from gpu_hunter_mcp.catalog import GPU_CATALOG
from gpu_hunter_mcp.provisioner import build_instance_payload, build_reservation_payload
from gpu_hunter_mcp.web_app import app


def test_catalog_contains_core_gpus() -> None:
    for slug in ("nvidia-h100-80gb", "nvidia-h200-141gb", "nvidia-a100-80gb", "nvidia-l4"):
        assert slug in GPU_CATALOG


def test_build_instance_and_reservation_payloads() -> None:
    dws = build_instance_payload("my-gcp-project", "us-central1-a", "nvidia-h100-80gb", 8, "DWS_FLEX_START")
    assert dws["scheduling"]["provisioning_model"] == "FLEX_START"
    assert dws["scheduling"]["max_run_duration"]["seconds"] == 7 * 24 * 3600

    t4 = build_instance_payload("my-gcp-project", "us-central1-a", "nvidia-tesla-t4", 2, "SPOT")
    assert t4["scheduling"]["provisioning_model"] == "SPOT"
    assert t4["guest_accelerators"][0]["accelerator_count"] == 2

    res = build_reservation_payload("asia-east1-a", "nvidia-l4", 1)
    assert res["specific_reservation_required"] is True
    assert res["specific_reservation"]["instance_properties"]["machine_type"] == "g2-standard-4"


def test_ui_root_serves_html() -> None:
    client = TestClient(app)
    resp = client.get("/")
    assert resp.status_code == 200
    assert "GPU Hunter for Claude on GCP" in resp.text
    assert "Live MCP Protocol Exchange" in resp.text
