from datetime import datetime, timezone
import os
from typing import Any
import uuid

from google.cloud import firestore


class FirestoreStore:
    """Firestore persistence for GPU hunt snapshots and user-scoped provisioning requests."""

    def __init__(self, project_id: str | None = None, database: str | None = None, client: Any | None = None) -> None:
        resolved = project_id or os.getenv("FIRESTORE_PROJECT_ID") or os.getenv("GOOGLE_CLOUD_PROJECT")
        db_name = database or os.getenv("FIRESTORE_DATABASE", "gpu-hunter")
        self.client = client or firestore.Client(project=resolved, database=db_name)

    def save_hunt(self, hunt_result: dict[str, Any]) -> str:
        hunt_id = str(uuid.uuid4())
        doc = {
            "hunt_id": hunt_id,
            "created_at": datetime.now(timezone.utc).isoformat(),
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

    def create_request(self, payload: dict[str, Any]) -> dict[str, Any]:
        req_id = str(uuid.uuid4())
        now = datetime.now(timezone.utc).isoformat()
        owner = str(payload.get("owner_email") or payload.get("requester_email") or "unknown").strip().lower()
        doc = {
            "request_id": req_id,
            "created_at": now,
            "updated_at": now,
            "owner_email": owner,
            "status": payload.get("status") or payload.get("readiness") or "AWAITING_APPROVAL",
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

    def list_requests(self, owner_email: str | None = None, limit: int = 25) -> list[dict[str, Any]]:
        col = self.client.collection("reservation_requests")
        if owner_email:
            # Filter by owner_email and sort in Python to avoid requiring a Firestore composite index
            snaps = col.where("owner_email", "==", owner_email.lower()).stream()
            items = [d.to_dict() for d in snaps]
            items.sort(key=lambda x: x.get("created_at", ""), reverse=True)
            return items[:limit]
        snaps = col.order_by("created_at", direction=firestore.Query.DESCENDING).limit(limit).stream()
        return [d.to_dict() for d in snaps]

    def claim_for_provisioning(self, request_id: str, owner_email: str) -> dict[str, Any]:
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
            now = datetime.now(timezone.utc).isoformat()
            tx.update(ref, {"status": "PROVISIONING", "updated_at": now})
            data["status"] = "PROVISIONING"
            data["updated_at"] = now
            return data

        return _txn(transaction)

    def update_request_status(self, request_id: str, status: str, extra: dict[str, Any] | None = None) -> dict[str, Any]:
        ref = self.client.collection("reservation_requests").document(request_id)
        updates: dict[str, Any] = {
            "status": status,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        if extra:
            updates.update(extra)
        ref.update(updates)
        return ref.get().to_dict()

    def decline_request(self, request_id: str, owner_email: str) -> dict[str, Any]:
        data = self.get_request(request_id, owner_email=owner_email)
        if not data:
            raise KeyError(f"Request '{request_id}' not found.")
        if data.get("status") != "AWAITING_APPROVAL":
            raise ValueError(f"Only AWAITING_APPROVAL requests can be declined (current: {data.get('status')}).")
        return self.update_request_status(request_id, "DECLINED")

    def delete_request(self, request_id: str, owner_email: str | None = None) -> bool:
        data = self.get_request(request_id, owner_email=owner_email)
        if not data:
            return False
        self.client.collection("reservation_requests").document(request_id).delete()
        return True
