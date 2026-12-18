from datetime import datetime, timedelta, timezone
import os
from typing import Any
import uuid

from google.cloud import firestore


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _now_iso() -> str:
    return _now_utc().isoformat()


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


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


def summarize_missions(missions: list[dict[str, Any]]) -> dict[str, Any]:
    counts = {
        "active": 0,
        "paused": 0,
        "match_found": 0,
        "provisioning": 0,
        "completed": 0,
        "expired": 0,
        "cancelled": 0,
        "failed": 0,
    }
    unread_alerts = 0
    total_attempts = 0

    for item in missions:
        st = str(item.get("status") or "").upper()
        key = st.lower()
        if key in counts:
            counts[key] += 1
        if item.get("unread_alert"):
            unread_alerts += 1
        total_attempts += int(item.get("attempt_count") or 0)

    return {
        "total": len(missions),
        **counts,
        "unread_alerts": unread_alerts,
        "total_attempts": total_attempts,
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
        allow_peer_approval: bool = False,
    ) -> dict[str, Any]:
        """Atomically validates ownership (or 4-eyes peer approval) & flips AWAITING_APPROVAL -> PROVISIONING."""
        ref = self.client.collection("reservation_requests").document(request_id)
        transaction = self.client.transaction()

        @firestore.transactional
        def _txn(tx: Any) -> dict[str, Any]:
            snap = ref.get(transaction=tx)
            if not snap.exists:
                raise KeyError(f"Request '{request_id}' not found.")
            data = snap.to_dict()
            is_peer = data.get("owner_email", "").lower() != owner_email.lower()
            if is_peer and not allow_peer_approval:
                raise PermissionError(f"Request '{request_id}' belongs to a different user.")
            if data.get("status") != "AWAITING_APPROVAL":
                raise ValueError(f"Request '{request_id}' cannot be approved from status '{data.get('status')}'.")
            now = _now_iso()
            history = _append_history(
                data.get("status_history"),
                status="PROVISIONING",
                actor=owner_email.lower(),
                note=f"{'Peer-approved' if is_peer else 'Approved'} via {call_source}",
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

    def list_provisioning_requests(self, limit: int = 100) -> list[dict[str, Any]]:
        """Lists all in-flight PROVISIONING requests across users for background GCP operation sync."""
        snaps = (
            self.client.collection("reservation_requests")
            .where("status", "==", "PROVISIONING")
            .limit(limit)
            .stream()
        )
        return [d.to_dict() for d in snaps]

    # ------------------------------------------------------------------
    # Background Hunt Missions, Events, and Email Notification Logs (v2)
    # ------------------------------------------------------------------

    def create_mission(self, payload: dict[str, Any]) -> dict[str, Any]:
        mission_id = str(payload.get("mission_id") or uuid.uuid4())
        now_dt = _now_utc()
        now = now_dt.isoformat()
        owner = str(payload.get("owner_email") or "unknown").strip().lower()
        duration_days = max(1, min(int(payload.get("duration_days") or 7), 30))
        poll_interval_seconds = max(300, min(int(payload.get("poll_interval_seconds") or 300), 86400))
        expires_at = str(payload.get("expires_at") or (now_dt + timedelta(days=duration_days)).isoformat())
        next_check_at = str(payload.get("next_check_at") or now)

        doc: dict[str, Any] = {
            "mission_id": mission_id,
            "owner_email": owner,
            "status": str(payload.get("status") or "ACTIVE").upper(),
            "action_mode": str(payload.get("action_mode") or "NOTIFY_AND_PROPOSE").upper(),
            "duration_days": duration_days,
            "poll_interval_seconds": poll_interval_seconds,
            "created_at": now,
            "updated_at": now,
            "expires_at": expires_at,
            "next_check_at": next_check_at,
            "attempt_count": 0,
            "last_checked_at": None,
            "last_summary": "Mission scheduled — waiting for first background probe.",
            "best_candidate": None,
            "cooldown_zones": {},
            "lease_until": None,
            "lease_owner": None,
            "linked_request_id": None,
            "notify_email": str(payload.get("notify_email") or owner).strip().lower(),
            "notify_cooldown_minutes": int(payload.get("notify_cooldown_minutes") or 60),
            "last_notified_at": None,
            "unread_alert": False,
            "unread_alert_summary": "",
            **payload,
        }
        doc["mission_id"] = mission_id
        doc["owner_email"] = owner
        doc["notify_email"] = str(doc.get("notify_email") or owner).strip().lower()
        self.client.collection("hunt_missions").document(mission_id).set(doc)
        self.add_mission_event(
            mission_id=mission_id,
            owner_email=owner,
            event_type="CREATED",
            summary=(
                f"Started {duration_days}-day background hunt for {doc.get('gpu_count')}x {doc.get('gpu_type')} "
                f"({doc.get('consumption_model', 'ANY')}, {doc.get('geo_constraint', 'GLOBAL')}, mode={doc['action_mode']})."
            ),
            details={
                "action_mode": doc["action_mode"],
                "poll_interval_seconds": poll_interval_seconds,
                "expires_at": expires_at,
                "notify_email": doc["notify_email"],
            },
        )
        return doc

    def get_mission(self, mission_id: str, owner_email: str | None = None) -> dict[str, Any] | None:
        snap = self.client.collection("hunt_missions").document(mission_id).get()
        if not snap.exists:
            return None
        data = snap.to_dict()
        if owner_email and data.get("owner_email", "").lower() != owner_email.lower():
            raise PermissionError(f"Mission '{mission_id}' belongs to a different user.")
        return data

    def list_missions(
        self,
        owner_email: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        col = self.client.collection("hunt_missions")
        if owner_email:
            snaps = col.where("owner_email", "==", owner_email.lower()).stream()
            items = [d.to_dict() for d in snaps]
        elif status:
            snaps = col.where("status", "==", status.upper()).stream()
            items = [d.to_dict() for d in snaps]
        else:
            snaps = col.order_by("created_at", direction=firestore.Query.DESCENDING).limit(limit).stream()
            items = [d.to_dict() for d in snaps]

        if status:
            target = status.upper()
            items = [m for m in items if str(m.get("status") or "").upper() == target]

        items.sort(key=lambda x: x.get("created_at", ""), reverse=True)
        return items[:limit]

    def list_active_missions(self, limit: int = 100) -> list[dict[str, Any]]:
        snaps = (
            self.client.collection("hunt_missions")
            .where("status", "==", "ACTIVE")
            .limit(limit)
            .stream()
        )
        items = [d.to_dict() for d in snaps]
        items.sort(key=lambda x: x.get("next_check_at", ""))
        return items

    def find_mission_by_linked_request(self, request_id: str) -> dict[str, Any] | None:
        snaps = (
            self.client.collection("hunt_missions")
            .where("linked_request_id", "==", request_id)
            .limit(1)
            .stream()
        )
        for snap in snaps:
            return snap.to_dict()
        return None

    def claim_mission_for_tick(
        self,
        mission_id: str,
        lease_owner: str,
        lease_seconds: int = 180,
        force: bool = False,
    ) -> dict[str, Any] | None:
        """Atomically acquires a short lease on an ACTIVE due mission so overlapping ticks never double-run it."""
        ref = self.client.collection("hunt_missions").document(mission_id)
        transaction = self.client.transaction()

        @firestore.transactional
        def _txn(tx: Any) -> dict[str, Any] | None:
            snap = ref.get(transaction=tx)
            if not snap.exists:
                return None
            data = snap.to_dict()
            if str(data.get("status") or "").upper() != "ACTIVE":
                return None
            now_dt = _now_utc()
            lease_dt = _parse_iso(data.get("lease_until"))
            if lease_dt and lease_dt > now_dt:
                return None
            if not force:
                next_dt = _parse_iso(data.get("next_check_at"))
                if next_dt and next_dt > now_dt:
                    return None
            lease_until = (now_dt + timedelta(seconds=lease_seconds)).isoformat()
            updates = {
                "lease_until": lease_until,
                "lease_owner": lease_owner,
                "updated_at": now_dt.isoformat(),
            }
            tx.update(ref, updates)
            data.update(updates)
            return data

        return _txn(transaction)

    def update_mission(self, mission_id: str, updates: dict[str, Any]) -> dict[str, Any]:
        ref = self.client.collection("hunt_missions").document(mission_id)
        merged = {**updates, "updated_at": _now_iso()}
        ref.update(merged)
        return ref.get().to_dict()

    def delete_mission(self, mission_id: str, owner_email: str | None = None) -> bool:
        data = self.get_mission(mission_id, owner_email=owner_email)
        if not data:
            return False
        self.client.collection("hunt_missions").document(mission_id).delete()
        return True

    def add_mission_event(
        self,
        *,
        mission_id: str,
        owner_email: str,
        event_type: str,
        summary: str,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        event_id = str(uuid.uuid4())
        doc = {
            "event_id": event_id,
            "mission_id": mission_id,
            "owner_email": owner_email.strip().lower(),
            "event_type": event_type.upper(),
            "timestamp": _now_iso(),
            "summary": summary,
            "details": details or {},
        }
        self.client.collection("mission_events").document(event_id).set(doc)
        return doc

    def list_mission_events(
        self,
        mission_id: str,
        owner_email: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        if owner_email:
            self.get_mission(mission_id, owner_email=owner_email)
        snaps = (
            self.client.collection("mission_events")
            .where("mission_id", "==", mission_id)
            .stream()
        )
        items = [d.to_dict() for d in snaps]
        items.sort(key=lambda x: x.get("timestamp", ""), reverse=True)
        return items[:limit]

    def save_notification_log(self, payload: dict[str, Any]) -> dict[str, Any]:
        nid = str(payload.get("notification_id") or uuid.uuid4())
        doc = {
            "notification_id": nid,
            "created_at": _now_iso(),
            "read": False,
            **payload,
        }
        doc["owner_email"] = str(doc.get("owner_email") or "").strip().lower()
        doc["to_email"] = str(doc.get("to_email") or doc["owner_email"]).strip().lower()
        self.client.collection("notification_logs").document(nid).set(doc)
        return doc

    def list_notification_logs(
        self,
        owner_email: str | None = None,
        mission_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        col = self.client.collection("notification_logs")
        if owner_email:
            snaps = col.where("owner_email", "==", owner_email.lower()).stream()
            items = [d.to_dict() for d in snaps]
        elif mission_id:
            snaps = col.where("mission_id", "==", mission_id).stream()
            items = [d.to_dict() for d in snaps]
        else:
            snaps = col.order_by("created_at", direction=firestore.Query.DESCENDING).limit(limit).stream()
            items = [d.to_dict() for d in snaps]

        if mission_id:
            items = [n for n in items if n.get("mission_id") == mission_id]
        items.sort(key=lambda x: x.get("created_at", ""), reverse=True)
        return items[:limit]

    def mark_notifications_read(self, owner_email: str, mission_id: str | None = None) -> int:
        owner = owner_email.strip().lower()
        snaps = (
            self.client.collection("notification_logs")
            .where("owner_email", "==", owner)
            .stream()
        )
        updated = 0
        for snap in snaps:
            data = snap.to_dict() or {}
            if mission_id and data.get("mission_id") != mission_id:
                continue
            if not data.get("read"):
                self.client.collection("notification_logs").document(snap.id).update({"read": True})
                updated += 1

        if mission_id:
            mission = self.get_mission(mission_id, owner_email=owner)
            if mission and mission.get("unread_alert"):
                self.update_mission(mission_id, {"unread_alert": False})
        else:
            for m in self.list_missions(owner_email=owner, limit=100):
                if m.get("unread_alert"):
                    self.update_mission(m["mission_id"], {"unread_alert": False})
        return updated

    def get_user_notification_settings(self, owner_email: str) -> dict[str, Any]:
        """Returns per-user notification channel settings (Slack, Google Chat, MS Teams, Custom Webhook)."""
        owner = owner_email.strip().lower()
        snap = self.client.collection("user_notification_settings").document(owner).get()
        if not snap.exists:
            return {
                "owner_email": owner,
                "google_chat_webhook_url": "",
                "slack_webhook_url": "",
                "teams_webhook_url": "",
                "custom_webhook_url": "",
                "custom_webhook_secret": "",
            }
        data = snap.to_dict() or {}
        return {
            "owner_email": owner,
            "google_chat_webhook_url": str(data.get("google_chat_webhook_url") or "").strip(),
            "slack_webhook_url": str(data.get("slack_webhook_url") or "").strip(),
            "teams_webhook_url": str(data.get("teams_webhook_url") or "").strip(),
            "custom_webhook_url": str(data.get("custom_webhook_url") or "").strip(),
            "custom_webhook_secret": str(data.get("custom_webhook_secret") or "").strip(),
            "updated_at": data.get("updated_at"),
        }

    def save_user_notification_settings(
        self,
        owner_email: str,
        *,
        google_chat_webhook_url: str | None = None,
        slack_webhook_url: str | None = None,
        teams_webhook_url: str | None = None,
        custom_webhook_url: str | None = None,
        custom_webhook_secret: str | None = None,
    ) -> dict[str, Any]:
        """Saves per-user notification settings in Firestore."""
        owner = owner_email.strip().lower()
        current = self.get_user_notification_settings(owner)
        if google_chat_webhook_url is not None:
            current["google_chat_webhook_url"] = google_chat_webhook_url.strip()
        if slack_webhook_url is not None:
            current["slack_webhook_url"] = slack_webhook_url.strip()
        if teams_webhook_url is not None:
            current["teams_webhook_url"] = teams_webhook_url.strip()
        if custom_webhook_url is not None:
            current["custom_webhook_url"] = custom_webhook_url.strip()
        if custom_webhook_secret is not None:
            current["custom_webhook_secret"] = custom_webhook_secret.strip()
        current["owner_email"] = owner
        current["updated_at"] = _now_iso()
        self.client.collection("user_notification_settings").document(owner).set(current)
        return current

    def record_zone_capacity_observation(
        self,
        *,
        zone: str,
        gpu_type: str,
        matched: bool,
        score: int,
        utc_hour: int,
    ) -> None:
        """Records a lightweight hourly hit/miss rollup for historical capacity memory & predictive Vertex AI."""
        doc_id = f"{gpu_type}__{zone}".replace("/", "_")
        ref = self.client.collection("zone_capacity_stats").document(doc_id)
        try:
            snap = ref.get()
            data = snap.to_dict() if snap.exists else {}
            hourly = dict(data.get("hourly_stats") or {})
            h_key = f"{int(utc_hour):02d}"
            bucket = dict(hourly.get(h_key) or {"checks": 0, "hits": 0})
            bucket["checks"] = int(bucket.get("checks", 0)) + 1
            if matched:
                bucket["hits"] = int(bucket.get("hits", 0)) + 1
            hourly[h_key] = bucket
            ref.set(
                {
                    "zone": zone,
                    "gpu_type": gpu_type,
                    "total_checks": int(data.get("total_checks", 0)) + 1,
                    "total_hits": int(data.get("total_hits", 0)) + (1 if matched else 0),
                    "last_score": int(score),
                    "hourly_stats": hourly,
                    "updated_at": _now_iso(),
                },
                merge=True,
            )
        except Exception:
            pass

    def get_zone_capacity_history(self, gpu_type: str, limit: int = 8) -> list[dict[str, Any]]:
        """Returns historical capacity hit rates by zone and best UTC hour for a GPU/TPU family."""
        try:
            snaps = (
                self.client.collection("zone_capacity_stats")
                .where("gpu_type", "==", gpu_type)
                .limit(limit)
                .stream()
            )
            results: list[dict[str, Any]] = []
            for snap in snaps:
                d = snap.to_dict() or {}
                total = max(1, int(d.get("total_checks") or 0))
                hits = int(d.get("total_hits") or 0)
                hourly = d.get("hourly_stats") or {}
                best_hour = None
                best_rate = -1.0
                for hk, hv in hourly.items():
                    c = max(1, int((hv or {}).get("checks") or 0))
                    rate = float((hv or {}).get("hits") or 0) / c
                    if rate > best_rate:
                        best_rate = rate
                        best_hour = hk
                results.append(
                    {
                        "zone": d.get("zone"),
                        "gpu_type": d.get("gpu_type"),
                        "total_checks": int(d.get("total_checks") or 0),
                        "hit_rate_pct": round((hits / total) * 100.0, 1),
                        "best_utc_hour": f"{best_hour}:00Z" if best_hour is not None else None,
                    }
                )
            results.sort(key=lambda x: (-x["hit_rate_pct"], -x["total_checks"]))
            return results
        except Exception:
            return []

    def record_vertex_ai_usage(self, model: str, trigger_reason: str) -> None:
        """Tracks monthly Vertex AI escalation call count for FinOps self-cost observability."""
        month_key = _now_utc().strftime("%Y-%m")
        ref = self.client.collection("system_telemetry").document(f"vertex_ai_{month_key}")
        try:
            snap = ref.get()
            data = snap.to_dict() if snap.exists else {}
            calls = int(data.get("escalations_count") or 0) + 1
            ref.set(
                {
                    "month": month_key,
                    "escalations_count": calls,
                    "last_model": model,
                    "last_trigger_reason": trigger_reason,
                    "updated_at": _now_iso(),
                },
                merge=True,
            )
        except Exception:
            pass

    def get_vertex_ai_usage_summary(self) -> dict[str, Any]:
        month_key = _now_utc().strftime("%Y-%m")
        try:
            snap = self.client.collection("system_telemetry").document(f"vertex_ai_{month_key}").get()
            if not snap.exists:
                return {"month": month_key, "escalations_count": 0, "est_monthly_cost_usd": 0.0}
            data = snap.to_dict() or {}
            calls = int(data.get("escalations_count") or 0)
            return {
                "month": month_key,
                "escalations_count": calls,
                "est_monthly_cost_usd": round(calls * 0.0012, 4),
                "last_model": data.get("last_model", ""),
                "updated_at": data.get("updated_at"),
            }
        except Exception:
            return {"month": month_key, "escalations_count": 0, "est_monthly_cost_usd": 0.0}
