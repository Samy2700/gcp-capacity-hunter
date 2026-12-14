from datetime import datetime, timezone
import os
from typing import Any
import uuid

from google.cloud import firestore


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _append_history(
    existing: Any,
    *,
    status: str,
    actor: str = "",
    note: str = "",
) -> list[dict[str, str]]:
    history = list(existing) if isinstance(existing, list) else []
    entry: dict[str, str] = {"status": status, "timestamp": _now_iso()}
    if actor:
        entry["actor"] = actor
    if note:
        entry["note"] = note
    history.append(entry)
    return history


def summarize_requests(requests: list[dict[str, Any]]) -> dict[str, Any]:
    awaiting = 0
    provisioning = 0
    provisioned = 0
    failed = 0
    declined = 0
    live_hourly_usd = 0.0
    pending_hourly_usd = 0.0
    live_gpus = 0

    for item in requests:
        st = str(item.get("status") or "").upper()
        cost = float(item.get("est_hourly_usd") or item.get("estimated_hourly_usd") or 0.0)
        gpus = int(item.get("gpu_count") or 0)
        if st == "AWAITING_APPROVAL":
            awaiting += 1
            pending_hourly_usd += cost
        elif st == "PROVISIONING":
            provisioning += 1
            live_hourly_usd += cost
            live_gpus += gpus
        elif st == "PROVISIONED":
            provisioned += 1
            live_hourly_usd += cost
            live_gpus += gpus
        elif st == "FAILED":
            failed += 1
        elif st == "DECLINED":
            declined += 1

    return {
        "total": len(requests),
        "awaiting_approval": awaiting,
        "provisioning": provisioning,
        "provisioned": provisioned,
        "active_live": provisioning + provisioned,
        "failed": failed,
        "declined": declined,
        "live_hourly_usd": round(live_hourly_usd, 2),
        "pending_hourly_usd": round(pending_hourly_usd, 2),
        "live_gpus": live_gpus,
    }


class FirestoreStore:
    """Firestore persistence for GPU hunt snapshots and user-scoped provisioning requests."""

    def __init__(self, project_id: str | None = None, database: str | None = None, client: Any | None = None) -> None:
        resolved = project_id or os.getenv("FIRESTORE_PROJECT_ID") or os.getenv("GOOGLE_CLOUD_PROJECT")
        db_name = database or os.getenv("FIRESTORE_DATABASE", "gcp-capacity-hunter")
        self.client = client or firestore.Client(project=resolved, database=db_name)

    def save_hunt(self, hunt_result: dict[str, Any]) -> str:
        hunt_id = str(uuid.uuid4())
        doc = {
            "hunt_id": hunt_id,
            "created_at": _now_iso(),
            **hunt_result,
        }
        self.client.collection("gpu_hunts").document(hunt_id).set(doc)
        return hunt_id

    def list_hunts(self, limit: int = 15) -> list[dict[str, Any]]:
        docs = (
            self.client.collection("gpu_hunts")
            .order_by("created_at", direction=firestore.Query.DESCENDING)
            .limit(limit)
            .stream()
        )
        return [d.to_dict() for d in docs]

    def delete_hunt(self, hunt_id: str) -> bool:
        ref = self.client.collection("gpu_hunts").document(hunt_id)
        snap = ref.get()
        if not snap.exists:
            return False
        ref.delete()
        return True

    def create_request(self, payload: dict[str, Any]) -> dict[str, Any]:
        req_id = str(uuid.uuid4())
        now = _now_iso()
        owner = str(payload.get("owner_email") or payload.get("requester_email") or "unknown").strip().lower()
        initial_status = str(payload.get("status") or payload.get("readiness") or "AWAITING_APPROVAL")
        doc = {
            "request_id": req_id,
            "created_at": now,
            "updated_at": now,
            "owner_email": owner,
            "status": initial_status,
            "status_history": [
                {
                    "status": initial_status,
                    "timestamp": now,
                    "actor": owner,
                    "note": "Proposal created ($0 spent until approved)",
                }
            ],
            **payload,
        }
        doc["owner_email"] = owner
        self.client.collection("reservation_requests").document(req_id).set(doc)
        return doc

    def get_request(self, request_id: str, owner_email: str | None = None) -> dict[str, Any] | None:
        snap = self.client.collection("reservation_requests").document(request_id).get()
        if not snap.exists:
            return None
        data = snap.to_dict()
        if owner_email and data.get("owner_email", "").lower() != owner_email.lower():
            raise PermissionError(f"Request '{request_id}' belongs to a different user.")
        return data

    def list_requests(self, owner_email: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        col = self.client.collection("reservation_requests")
        if owner_email:
            # Filter by owner_email and sort in Python to avoid requiring a Firestore composite index
            snaps = col.where("owner_email", "==", owner_email.lower()).stream()
            items = [d.to_dict() for d in snaps]
            items.sort(key=lambda x: x.get("created_at", ""), reverse=True)
            return items[:limit]
        snaps = col.order_by("created_at", direction=firestore.Query.DESCENDING).limit(limit).stream()
        return [d.to_dict() for d in snaps]

    def claim_for_provisioning(
        self,
        request_id: str,
        owner_email: str,
        call_source: str = "web_ui",
    ) -> dict[str, Any]:
        """Atomically validates ownership & flips AWAITING_APPROVAL -> PROVISIONING to prevent double-provisioning."""
        ref = self.client.collection("reservation_requests").document(request_id)
        transaction = self.client.transaction()

        @firestore.transactional
        def _txn(tx: Any) -> dict[str, Any]:
            snap = ref.get(transaction=tx)
            if not snap.exists:
                raise KeyError(f"Request '{request_id}' not found.")
            data = snap.to_dict()
            if data.get("owner_email", "").lower() != owner_email.lower():
                raise PermissionError(f"Request '{request_id}' belongs to a different user.")
            if data.get("status") != "AWAITING_APPROVAL":
                raise ValueError(f"Request '{request_id}' cannot be approved from status '{data.get('status')}'.")
            now = _now_iso()
            history = _append_history(
                data.get("status_history"),
                status="PROVISIONING",
                actor=owner_email.lower(),
                note=f"Approved via {call_source}",
            )
            updates = {
                "status": "PROVISIONING",
                "updated_at": now,
                "approved_at": now,
                "approved_by": owner_email.lower(),
                "approval_source": call_source,
                "status_history": history,
            }
            tx.update(ref, updates)
            data.update(updates)
            return data

        return _txn(transaction)

    def update_request_status(
        self,
        request_id: str,
        status: str,
        extra: dict[str, Any] | None = None,
        actor: str = "",
        note: str = "",
    ) -> dict[str, Any]:
        ref = self.client.collection("reservation_requests").document(request_id)
        snap = ref.get()
        current = snap.to_dict() if snap.exists else {}
        history = _append_history(
            current.get("status_history"),
            status=status,
            actor=actor,
            note=note or str((extra or {}).get("operation_note") or (extra or {}).get("error") or ""),
        )
        updates: dict[str, Any] = {
            "status": status,
            "updated_at": _now_iso(),
            "status_history": history,
        }
        if extra:
            updates.update(extra)
        ref.update(updates)
        return ref.get().to_dict()

    def decline_request(
        self,
        request_id: str,
        owner_email: str,
        reason: str = "",
    ) -> dict[str, Any]:
        data = self.get_request(request_id, owner_email=owner_email)
        if not data:
            raise KeyError(f"Request '{request_id}' not found.")
        if data.get("status") != "AWAITING_APPROVAL":
            raise ValueError(f"Only AWAITING_APPROVAL requests can be declined (current: {data.get('status')}).")
        now = _now_iso()
        clean_reason = reason.strip()
        extra: dict[str, Any] = {
            "declined_at": now,
            "declined_by": owner_email.lower(),
        }
        if clean_reason:
            extra["decline_reason"] = clean_reason
        return self.update_request_status(
            request_id,
            "DECLINED",
            extra=extra,
            actor=owner_email.lower(),
            note=clean_reason or "Declined by user",
        )

    def delete_request(self, request_id: str, owner_email: str | None = None) -> bool:
        data = self.get_request(request_id, owner_email=owner_email)
        if not data:
            return False
        self.client.collection("reservation_requests").document(request_id).delete()
        return True

    def cleanup_finished_requests(self, owner_email: str) -> int:
        """Deletes non-live DECLINED and FAILED requests belonging to owner_email."""
        col = self.client.collection("reservation_requests")
        snaps = col.where("owner_email", "==", owner_email.lower()).stream()
        deleted = 0
        for snap in snaps:
            data = snap.to_dict() or {}
            if data.get("status") in ("DECLINED", "FAILED"):
                col.document(snap.id).delete()
                deleted += 1
        return deleted
