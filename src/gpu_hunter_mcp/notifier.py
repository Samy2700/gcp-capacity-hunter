from email.message import EmailMessage
import hashlib
import hmac
import html
import json
import os
import smtplib
import ssl
from typing import Any
from urllib.parse import urlparse

import httpx


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def get_email_config_status() -> dict[str, Any]:
    """Returns non-secret diagnostics describing the active email delivery provider."""
    resend_key = _env("RESEND_API_KEY")
    sendgrid_key = _env("SENDGRID_API_KEY")
    smtp_host = _env("SMTP_HOST")
    smtp_port = int(_env("SMTP_PORT", "587") or "587")
    smtp_user = _env("SMTP_USERNAME")
    from_addr = _env("EMAIL_FROM") or _env("SMTP_FROM") or smtp_user or "capacity-hunter@localhost"

    if resend_key:
        return {
            "configured": True,
            "provider": "resend",
            "from_address": from_addr,
            "detail": f"Resend HTTPS API (from: {from_addr})",
        }
    if sendgrid_key:
        return {
            "configured": True,
            "provider": "sendgrid",
            "from_address": from_addr,
            "detail": f"SendGrid HTTPS API (from: {from_addr})",
        }
    if smtp_host:
        return {
            "configured": True,
            "provider": "smtp",
            "from_address": from_addr,
            "smtp_host": smtp_host,
            "smtp_port": smtp_port,
            "detail": f"SMTP {smtp_host}:{smtp_port} (from: {from_addr})",
        }
    return {
        "configured": False,
        "provider": "none",
        "from_address": from_addr,
        "detail": (
            "No live email provider configured yet — alerts are saved in Firestore (Web Dashboard & Claude). "
            "Configure SMTP_HOST/SMTP_USERNAME/SMTP_PASSWORD or RESEND_API_KEY / SENDGRID_API_KEY to send live emails."
        ),
    }


def _send_via_smtp(*, to_email: str, subject: str, body_text: str, body_html: str) -> dict[str, Any]:
    host = _env("SMTP_HOST")
    port = int(_env("SMTP_PORT", "587") or "587")
    username = _env("SMTP_USERNAME")
    password = _env("SMTP_PASSWORD")
    from_addr = _env("EMAIL_FROM") or _env("SMTP_FROM") or username
    use_ssl = _env("SMTP_USE_SSL", "false").lower() == "true" or port == 465
    use_tls = _env("SMTP_USE_TLS", "true").lower() != "false" and not use_ssl

    if not from_addr:
        raise ValueError("EMAIL_FROM, SMTP_FROM, or SMTP_USERNAME must be set for SMTP delivery.")

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = from_addr
    msg["To"] = to_email
    msg.set_content(body_text)
    if body_html:
        msg.add_alternative(body_html, subtype="html")

    context = ssl.create_default_context()
    if use_ssl:
        with smtplib.SMTP_SSL(host, port, timeout=15, context=context) as server:
            if username and password:
                server.login(username, password)
            server.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=15) as server:
            server.ehlo()
            if use_tls:
                server.starttls(context=context)
                server.ehlo()
            if username and password:
                server.login(username, password)
            server.send_message(msg)

    return {"ok": True, "provider": "smtp", "status": "SENT", "error": ""}


def _send_via_resend(*, to_email: str, subject: str, body_text: str, body_html: str) -> dict[str, Any]:
    api_key = _env("RESEND_API_KEY")
    from_addr = _env("EMAIL_FROM") or _env("SMTP_FROM") or "Capacity Hunter <onboarding@resend.dev>"
    payload: dict[str, Any] = {
        "from": from_addr,
        "to": [to_email],
        "subject": subject,
        "text": body_text,
    }
    if body_html:
        payload["html"] = body_html

    with httpx.Client(timeout=15.0) as client:
        resp = client.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json=payload,
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"Resend API error {resp.status_code}: {resp.text[:300]}")
    return {"ok": True, "provider": "resend", "status": "SENT", "error": ""}


def _send_via_sendgrid(*, to_email: str, subject: str, body_text: str, body_html: str) -> dict[str, Any]:
    api_key = _env("SENDGRID_API_KEY")
    from_addr = _env("EMAIL_FROM") or _env("SMTP_FROM")
    if not from_addr:
        raise ValueError("EMAIL_FROM or SMTP_FROM must be set for SendGrid delivery.")
    content = [{"type": "text/plain", "value": body_text}]
    if body_html:
        content.append({"type": "text/html", "value": body_html})
    payload = {
        "personalizations": [{"to": [{"email": to_email}]}],
        "from": {"email": from_addr},
        "subject": subject,
        "content": content,
    }
    with httpx.Client(timeout=15.0) as client:
        resp = client.post(
            "https://api.sendgrid.com/v3/mail/send",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json=payload,
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"SendGrid API error {resp.status_code}: {resp.text[:300]}")
    return {"ok": True, "provider": "sendgrid", "status": "SENT", "error": ""}


def deliver_email(
    *,
    to_email: str,
    subject: str,
    body_text: str,
    body_html: str = "",
) -> dict[str, Any]:
    """
    Sends an email using the configured transport (Resend, SendGrid, or SMTP).
    If no transport is configured, returns LOGGED_ONLY cleanly instead of raising.
    """
    cfg = get_email_config_status()
    provider = cfg["provider"]
    if not cfg["configured"]:
        return {
            "ok": True,
            "provider": "none",
            "status": "LOGGED_ONLY",
            "error": "",
            "hint": cfg["detail"],
        }

    try:
        if provider == "resend":
            return _send_via_resend(to_email=to_email, subject=subject, body_text=body_text, body_html=body_html)
        if provider == "sendgrid":
            return _send_via_sendgrid(to_email=to_email, subject=subject, body_text=body_text, body_html=body_html)
        if provider == "smtp":
            return _send_via_smtp(to_email=to_email, subject=subject, body_text=body_text, body_html=body_html)
    except Exception as exc:
        return {
            "ok": False,
            "provider": provider,
            "status": "FAILED",
            "error": str(exc),
        }

    return {"ok": True, "provider": "none", "status": "LOGGED_ONLY", "error": ""}


def _dashboard_url() -> str:
    return _env("PUBLIC_BASE_URL").rstrip("/")


def build_email_content(
    *,
    event_type: str,
    headline: str,
    summary: str,
    facts: list[tuple[str, str]],
    next_steps: list[str],
) -> tuple[str, str, str]:
    subject = f"[Capacity Hunter] {headline}"
    dash_url = _dashboard_url()

    lines = [
        headline,
        "=" * len(headline),
        "",
        summary,
        "",
        "Details:",
    ]
    for label, value in facts:
        lines.append(f"  - {label}: {value}")
    if next_steps:
        lines.append("")
        lines.append("Next Steps:")
        for idx, step in enumerate(next_steps, 1):
            lines.append(f"  {idx}. {step}")
    if dash_url:
        lines.append("")
        lines.append(f"Open Capacity Hunter Web Dashboard: {dash_url}")
    body_text = "\n".join(lines)

    rows_html = "".join(
        f"<tr><td style='padding:6px 10px;border-bottom:1px solid #e2e8f0;color:#475569;font-weight:600;'>{html.escape(k)}</td>"
        f"<td style='padding:6px 10px;border-bottom:1px solid #e2e8f0;color:#0f172a;'>{html.escape(v)}</td></tr>"
        for k, v in facts
    )
    steps_html = (
        "<ol style='margin:8px 0 0 18px;padding:0;color:#1e293b;'>"
        + "".join(f"<li style='margin:4px 0;'>{html.escape(s)}</li>" for s in next_steps)
        + "</ol>"
        if next_steps
        else ""
    )
    cta_html = (
        f"<p style='margin-top:16px;'><a href='{html.escape(dash_url)}' "
        f"style='display:inline-block;padding:10px 16px;background:#1a56db;color:#ffffff;"
        f"text-decoration:none;border-radius:6px;font-weight:600;'>Open Capacity Hunter Dashboard</a></p>"
        if dash_url
        else ""
    )
    badge_color = (
        "#16794c" if event_type in ("PROVISIONED", "MATCH_FOUND", "PROPOSAL_CREATED", "CALENDAR_MATCH", "TEST")
        else ("#c92a2a" if event_type == "FAILED" else "#a85a00")
    )
    body_html = f"""<!DOCTYPE html>
<html>
<body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;background:#f8fafc;padding:20px;color:#0f172a;">
  <div style="max-width:620px;margin:0 auto;background:#ffffff;border:1px solid #dce2ec;border-radius:10px;padding:22px;">
    <div style="display:inline-block;padding:3px 10px;border-radius:999px;background:{badge_color};color:#fff;font-size:11px;font-weight:700;letter-spacing:0.03em;">
      {html.escape(event_type)}
    </div>
    <h2 style="margin:10px 0 6px;font-size:19px;">{html.escape(headline)}</h2>
    <p style="margin:0 0 14px;color:#334155;font-size:14px;">{html.escape(summary)}</p>
    <table style="width:100%;border-collapse:collapse;font-size:13px;background:#f8fafc;border-radius:6px;">
      {rows_html}
    </table>
    {steps_html}
    {cta_html}
    <p style="margin-top:18px;font-size:11.5px;color:#64748b;">
      Sent by Capacity Hunter v2 Autonomous Background Agent inside your GCP project.
    </p>
  </div>
</body>
</html>"""
    return subject, body_text, body_html


def send_and_log_email(
    *,
    store: Any,
    owner_email: str,
    to_email: str,
    event_type: str,
    headline: str,
    summary: str,
    facts: list[tuple[str, str]],
    next_steps: list[str],
    mission_id: str | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Formats, delivers (if configured), and persists an email notification to Firestore."""
    target = (to_email or owner_email).strip().lower()
    subject, body_text, body_html = build_email_content(
        event_type=event_type,
        headline=headline,
        summary=summary,
        facts=facts,
        next_steps=next_steps,
    )
    delivery = deliver_email(
        to_email=target,
        subject=subject,
        body_text=body_text,
        body_html=body_html,
    )
    log_doc = store.save_notification_log({
        "owner_email": owner_email.strip().lower(),
        "to_email": target,
        "mission_id": mission_id,
        "request_id": request_id,
        "channel": "email",
        "event_type": event_type.upper(),
        "subject": subject,
        "body_text": body_text,
        "body_html": body_html,
        "status": delivery["status"],
        "provider": delivery["provider"],
        "error": delivery.get("error", ""),
    })
    return {**delivery, "notification": log_doc}


# ----------------------------------------------------------------------
# Google Chat Incoming Webhook Notifications (Rich cardsV2 Bot Alerts)
# ----------------------------------------------------------------------


def validate_google_chat_webhook_url(url: str) -> str:
    """Validates a Google Chat Incoming Webhook URL strictly to prevent SSRF."""
    clean = (url or "").strip()
    if not clean:
        return ""
    parsed = urlparse(clean)
    if parsed.scheme.lower() != "https":
        raise ValueError("Google Chat webhook URL must start with https://")
    host = (parsed.hostname or "").lower()
    if host != "chat.googleapis.com":
        raise ValueError(
            "Google Chat webhook URL must point to https://chat.googleapis.com/v1/spaces/... "
            f"(got host '{host or 'empty'}')."
        )
    if not parsed.path.startswith("/v1/spaces/"):
        raise ValueError("Google Chat webhook URL path must start with /v1/spaces/...")
    return clean


def validate_slack_webhook_url(url: str) -> str:
    """Validates a Slack Incoming Webhook URL strictly to prevent SSRF."""
    clean = (url or "").strip()
    if not clean:
        return ""
    parsed = urlparse(clean)
    if parsed.scheme.lower() != "https":
        raise ValueError("Slack webhook URL must start with https://")
    host = (parsed.hostname or "").lower()
    if host not in ("hooks.slack.com", "hooks.slack-gov.com"):
        raise ValueError(
            "Slack webhook URL must point to https://hooks.slack.com/services/... "
            f"(got host '{host or 'empty'}')."
        )
    if not parsed.path.startswith("/services/"):
        raise ValueError("Slack webhook URL path must start with /services/...")
    return clean


def validate_teams_webhook_url(url: str) -> str:
    """Validates a Microsoft Teams Incoming Webhook / Power Automate Workflow URL."""
    clean = (url or "").strip()
    if not clean:
        return ""
    parsed = urlparse(clean)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https":
        raise ValueError("Microsoft Teams webhook URL must use https://.")
    allowed_suffixes = (".webhook.office.com", ".logic.azure.com", ".api.powerplatform.com")
    if not host.endswith(allowed_suffixes):
        raise ValueError(
            "Microsoft Teams webhook URL must be on *.webhook.office.com, *.logic.azure.com, or *.api.powerplatform.com."
        )
    return clean


def validate_custom_webhook_url(url: str) -> str:
    """Validates an HTTPS generic enterprise webhook URL (blocks localhost / metadata SSRF)."""
    clean = (url or "").strip()
    if not clean:
        return ""
    parsed = urlparse(clean)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https":
        raise ValueError("Custom webhook URL must use https://.")
    if not host or host in ("localhost", "127.0.0.1", "metadata.google.internal", "169.254.169.254") or host.startswith("10.") or host.startswith("192.168."):
        raise ValueError("Custom webhook URL cannot target private/local/metadata addresses.")
    return clean


def detect_and_validate_chat_webhook_url(url: str) -> tuple[str, str]:
    """Auto-detects and strictly validates a Slack, Google Chat, or Microsoft Teams Webhook URL."""
    clean = (url or "").strip()
    if not clean:
        return "none", ""
    parsed = urlparse(clean)
    host = (parsed.hostname or "").lower()
    if host in ("hooks.slack.com", "hooks.slack-gov.com"):
        return "slack", validate_slack_webhook_url(clean)
    if host == "chat.googleapis.com":
        return "google_chat", validate_google_chat_webhook_url(clean)
    if host.endswith((".webhook.office.com", ".logic.azure.com", ".api.powerplatform.com")):
        return "teams", validate_teams_webhook_url(clean)
    raise ValueError(
        "Unsupported webhook URL. Paste a Slack webhook (https://hooks.slack.com/services/...), "
        "Google Chat webhook (https://chat.googleapis.com/v1/spaces/...), "
        "or Microsoft Teams webhook (https://*.webhook.office.com/... or *.logic.azure.com/...)."
    )


def mask_webhook_url(url: str) -> str:
    """Masks sensitive tokens/secrets before returning a webhook URL to the UI."""
    clean = (url or "").strip()
    if not clean:
        return ""
    parsed = urlparse(clean)
    host = (parsed.hostname or "").lower()
    if host in ("hooks.slack.com", "hooks.slack-gov.com"):
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) >= 3 and parts[0] == "services":
            return f"{parsed.scheme}://{parsed.netloc}/services/{parts[1]}/{parts[2]}/***"
        return f"{parsed.scheme}://{parsed.netloc}/services/***"
    base = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
    return f"{base}?key=***&token=***" if parsed.query else base


def resolve_slack_webhook(store: Any | None, owner_email: str) -> tuple[str, str]:
    """Returns (webhook_url, source) checking user's Firestore settings first, then SLACK_WEBHOOK_URL env var."""
    if store is not None and hasattr(store, "get_user_notification_settings") and owner_email:
        try:
            settings = store.get_user_notification_settings(owner_email)
            user_url = str(settings.get("slack_webhook_url") or "").strip()
            if user_url:
                return user_url, "user_settings"
        except Exception:
            pass
    env_url = _env("SLACK_WEBHOOK_URL")
    if env_url:
        return env_url, "server_env"
    return "", "none"


def resolve_google_chat_webhook(store: Any | None, owner_email: str) -> tuple[str, str]:
    """Returns (webhook_url, source) checking user's Firestore settings first, then env var fallback."""
    if store is not None and hasattr(store, "get_user_notification_settings") and owner_email:
        try:
            settings = store.get_user_notification_settings(owner_email)
            user_url = str(settings.get("google_chat_webhook_url") or "").strip()
            if user_url:
                return user_url, "user_settings"
        except Exception:
            pass
    env_url = _env("GOOGLE_CHAT_WEBHOOK_URL")
    if env_url:
        return env_url, "server_env"
    return "", "none"


def resolve_teams_webhook(store: Any | None, owner_email: str) -> tuple[str, str]:
    """Returns (webhook_url, source) checking user's Firestore settings first, then TEAMS_WEBHOOK_URL env var."""
    if store is not None and hasattr(store, "get_user_notification_settings") and owner_email:
        try:
            settings = store.get_user_notification_settings(owner_email)
            user_url = str(settings.get("teams_webhook_url") or "").strip()
            if user_url:
                return user_url, "user_settings"
        except Exception:
            pass
    env_url = _env("TEAMS_WEBHOOK_URL")
    if env_url:
        return env_url, "server_env"
    return "", "none"


def resolve_custom_webhook(store: Any | None, owner_email: str) -> tuple[str, str, str]:
    """Returns (webhook_url, hmac_secret, source) for optional HMAC-SHA256 signed webhooks."""
    if store is not None and hasattr(store, "get_user_notification_settings") and owner_email:
        try:
            settings = store.get_user_notification_settings(owner_email)
            user_url = str(settings.get("custom_webhook_url") or "").strip()
            if user_url:
                return user_url, str(settings.get("custom_webhook_secret") or "").strip(), "user_settings"
        except Exception:
            pass
    env_url = _env("CUSTOM_WEBHOOK_URL")
    if env_url:
        return env_url, _env("CUSTOM_WEBHOOK_SECRET"), "server_env"
    return "", "", "none"


def get_notification_channels_status(store: Any | None, owner_email: str) -> dict[str, Any]:
    """Returns safe non-secret status for Slack, Google Chat, Microsoft Teams, Custom Webhook, and Email channels."""
    slack_url, slack_source = resolve_slack_webhook(store, owner_email)
    gchat_url, gchat_source = resolve_google_chat_webhook(store, owner_email)
    teams_url, teams_source = resolve_teams_webhook(store, owner_email)
    custom_url, _, custom_source = resolve_custom_webhook(store, owner_email)
    email_cfg = get_email_config_status()
    return {
        "slack": {
            "configured": bool(slack_url),
            "source": slack_source,
            "masked_url": mask_webhook_url(slack_url),
            "detail": (
                f"Connected ({mask_webhook_url(slack_url)})"
                if slack_url
                else "Not connected yet — paste a Slack Incoming Webhook URL to receive instant bot alerts."
            ),
        },
        "google_chat": {
            "configured": bool(gchat_url),
            "source": gchat_source,
            "masked_url": mask_webhook_url(gchat_url),
            "detail": (
                f"Connected ({mask_webhook_url(gchat_url)})"
                if gchat_url
                else "Not connected yet — paste a Google Chat Space Incoming Webhook URL."
            ),
        },
        "teams": {
            "configured": bool(teams_url),
            "source": teams_source,
            "masked_url": mask_webhook_url(teams_url),
            "detail": (
                f"Connected ({mask_webhook_url(teams_url)})"
                if teams_url
                else "Not connected yet — paste a Microsoft Teams / Power Automate webhook URL."
            ),
        },
        "custom_webhook": {
            "configured": bool(custom_url),
            "source": custom_source,
            "masked_url": mask_webhook_url(custom_url),
            "detail": (
                f"Connected ({mask_webhook_url(custom_url)}, HMAC-SHA256 signed)"
                if custom_url
                else "Not configured."
            ),
        },
        "email": email_cfg,
    }


def build_google_chat_card(
    *,
    event_type: str,
    headline: str,
    summary: str,
    facts: list[tuple[str, str]],
    next_steps: list[str],
) -> dict[str, Any]:
    """Builds a clean Google Chat Incoming Webhook payload with text fallback and rich cardsV2."""
    dash_url = _dashboard_url()
    widgets: list[dict[str, Any]] = [
        {"textParagraph": {"text": summary}},
    ]
    for label, value in facts:
        widgets.append({
            "decoratedText": {
                "topLabel": str(label),
                "text": str(value),
                "wrapText": True,
            }
        })

    sections: list[dict[str, Any]] = [
        {
            "header": headline,
            "widgets": widgets,
        }
    ]

    step_widgets: list[dict[str, Any]] = []
    if next_steps:
        step_lines = "<br>".join(f"{idx}. {html.escape(step)}" for idx, step in enumerate(next_steps, 1))
        step_widgets.append({"textParagraph": {"text": step_lines}})
    if dash_url:
        step_widgets.append({
            "buttonList": {
                "buttons": [
                    {
                        "text": "Open Capacity Hunter Dashboard",
                        "onClick": {"openLink": {"url": dash_url}},
                    }
                ]
            }
        })
    if step_widgets:
        sections.append({"header": "Next Steps", "widgets": step_widgets})

    return {
        "text": f"[Capacity Hunter · {event_type.upper()}] {headline}\n{summary}",
        "cardsV2": [
            {
                "cardId": f"capacity-hunter-{event_type.lower()}",
                "card": {
                    "header": {
                        "title": "Capacity Hunter Bot",
                        "subtitle": f"{event_type.upper()} · Autonomous GCP GPU Agent",
                    },
                    "sections": sections,
                },
            }
        ],
    }


def deliver_google_chat_card(
    *,
    webhook_url: str,
    event_type: str,
    headline: str,
    summary: str,
    facts: list[tuple[str, str]],
    next_steps: list[str],
) -> dict[str, Any]:
    """Posts a rich card message to a validated Google Chat Incoming Webhook URL."""
    try:
        valid_url = validate_google_chat_webhook_url(webhook_url)
    except ValueError as exc:
        return {"ok": False, "provider": "google_chat", "status": "FAILED", "error": str(exc)}

    if not valid_url:
        return {
            "ok": True,
            "provider": "google_chat",
            "status": "LOGGED_ONLY",
            "error": "",
            "hint": "No Google Chat webhook URL configured.",
        }

    payload = build_google_chat_card(
        event_type=event_type,
        headline=headline,
        summary=summary,
        facts=facts,
        next_steps=next_steps,
    )
    try:
        with httpx.Client(timeout=15.0) as client:
            resp = client.post(
                valid_url,
                headers={"Content-Type": "application/json; charset=UTF-8"},
                json=payload,
            )
            if resp.status_code >= 400:
                return {
                    "ok": False,
                    "provider": "google_chat",
                    "status": "FAILED",
                    "error": f"Google Chat webhook error {resp.status_code}: {resp.text[:300]}",
                }
        return {"ok": True, "provider": "google_chat", "status": "SENT", "error": ""}
    except Exception as exc:
        return {"ok": False, "provider": "google_chat", "status": "FAILED", "error": str(exc)}


def send_and_log_google_chat(
    *,
    store: Any,
    owner_email: str,
    webhook_url: str,
    event_type: str,
    headline: str,
    summary: str,
    facts: list[tuple[str, str]],
    next_steps: list[str],
    mission_id: str | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Posts a Google Chat card and logs the delivery record to Firestore notification_logs."""
    subject, body_text, _ = build_email_content(
        event_type=event_type,
        headline=headline,
        summary=summary,
        facts=facts,
        next_steps=next_steps,
    )
    delivery = deliver_google_chat_card(
        webhook_url=webhook_url,
        event_type=event_type,
        headline=headline,
        summary=summary,
        facts=facts,
        next_steps=next_steps,
    )
    log_doc = store.save_notification_log({
        "owner_email": owner_email.strip().lower(),
        "to_email": mask_webhook_url(webhook_url) or owner_email.strip().lower(),
        "mission_id": mission_id,
        "request_id": request_id,
        "channel": "google_chat",
        "event_type": event_type.upper(),
        "subject": subject,
        "body_text": body_text,
        "body_html": "",
        "status": delivery["status"],
        "provider": "google_chat",
        "error": delivery.get("error", ""),
    })
    return {**delivery, "notification": log_doc}


def build_slack_payload(
    *,
    event_type: str,
    headline: str,
    summary: str,
    facts: list[tuple[str, str]],
    next_steps: list[str],
) -> dict[str, Any]:
    """Builds a rich Slack Block Kit message posted by the Capacity Hunter bot."""
    dash_url = _dashboard_url()
    header_text = headline[:148]
    blocks: list[dict[str, Any]] = [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": header_text, "emoji": True},
        },
        {
            "type": "context",
            "elements": [
                {"type": "mrkdwn", "text": f"*Capacity Hunter Bot* · `{event_type.upper()}`"},
            ],
        },
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": summary},
        },
    ]

    if facts:
        fields = [
            {"type": "mrkdwn", "text": f"*{label}*\n{value}"}
            for label, value in facts[:10]
        ]
        blocks.append({"type": "section", "fields": fields})

    if next_steps:
        steps_md = "\n".join(f"{idx}. {step}" for idx, step in enumerate(next_steps, 1))
        blocks.append({
            "type": "section",
            "text": {"type": "mrkdwn", "text": f"*Next Steps:*\n{steps_md}"},
        })

    if dash_url:
        blocks.append({
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "style": "primary",
                    "text": {"type": "plain_text", "text": "Open Capacity Hunter Dashboard", "emoji": True},
                    "url": dash_url,
                }
            ],
        })

    return {
        "text": f"[Capacity Hunter · {event_type.upper()}] {headline}\n{summary}",
        "blocks": blocks,
    }


def deliver_slack_message(
    *,
    webhook_url: str,
    event_type: str,
    headline: str,
    summary: str,
    facts: list[tuple[str, str]],
    next_steps: list[str],
) -> dict[str, Any]:
    """Posts a rich Block Kit message to a validated Slack Incoming Webhook URL."""
    try:
        valid_url = validate_slack_webhook_url(webhook_url)
    except ValueError as exc:
        return {"ok": False, "provider": "slack", "status": "FAILED", "error": str(exc)}

    if not valid_url:
        return {
            "ok": True,
            "provider": "slack",
            "status": "LOGGED_ONLY",
            "error": "",
            "hint": "No Slack webhook URL configured.",
        }

    payload = build_slack_payload(
        event_type=event_type,
        headline=headline,
        summary=summary,
        facts=facts,
        next_steps=next_steps,
    )
    try:
        with httpx.Client(timeout=15.0) as client:
            resp = client.post(
                valid_url,
                headers={"Content-Type": "application/json; charset=UTF-8"},
                json=payload,
            )
            if resp.status_code >= 400:
                return {
                    "ok": False,
                    "provider": "slack",
                    "status": "FAILED",
                    "error": f"Slack webhook error {resp.status_code}: {resp.text[:300]}",
                }
        return {"ok": True, "provider": "slack", "status": "SENT", "error": ""}
    except Exception as exc:
        return {"ok": False, "provider": "slack", "status": "FAILED", "error": str(exc)}


def send_and_log_slack(
    *,
    store: Any,
    owner_email: str,
    webhook_url: str,
    event_type: str,
    headline: str,
    summary: str,
    facts: list[tuple[str, str]],
    next_steps: list[str],
    mission_id: str | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Posts a Slack Block Kit card and logs the delivery record to Firestore notification_logs."""
    subject, body_text, _ = build_email_content(
        event_type=event_type,
        headline=headline,
        summary=summary,
        facts=facts,
        next_steps=next_steps,
    )
    delivery = deliver_slack_message(
        webhook_url=webhook_url,
        event_type=event_type,
        headline=headline,
        summary=summary,
        facts=facts,
        next_steps=next_steps,
    )
    log_doc = store.save_notification_log({
        "owner_email": owner_email.strip().lower(),
        "to_email": mask_webhook_url(webhook_url) or owner_email.strip().lower(),
        "mission_id": mission_id,
        "request_id": request_id,
        "channel": "slack",
        "event_type": event_type.upper(),
        "subject": subject,
        "body_text": body_text,
        "body_html": "",
        "status": delivery["status"],
        "provider": "slack",
        "error": delivery.get("error", ""),
    })
    return {**delivery, "notification": log_doc}


def build_teams_adaptive_card(
    *,
    event_type: str,
    headline: str,
    summary: str,
    facts: list[tuple[str, str]],
    next_steps: list[str],
) -> dict[str, Any]:
    """Builds a Microsoft Teams Adaptive Card (v1.4) webhook payload."""
    dash_url = _dashboard_url()
    body: list[dict[str, Any]] = [
        {"type": "TextBlock", "text": f"Capacity Hunter · {event_type.upper()}", "size": "Small", "isSubtle": True, "weight": "Bolder"},
        {"type": "TextBlock", "text": headline, "size": "Medium", "weight": "Bolder", "wrap": True},
        {"type": "TextBlock", "text": summary, "wrap": True},
    ]
    if facts:
        body.append(
            {
                "type": "FactSet",
                "facts": [{"title": str(k), "value": str(v)} for k, v in facts],
            }
        )
    if next_steps:
        body.append(
            {
                "type": "TextBlock",
                "text": "Next Steps:\n" + "\n".join(f"- {s}" for s in next_steps),
                "wrap": True,
            }
        )
    actions = [{"type": "Action.OpenUrl", "title": "Open Capacity Hunter Dashboard", "url": dash_url}] if dash_url else []
    return {
        "type": "message",
        "attachments": [
            {
                "contentType": "application/vnd.microsoft.card.adaptive",
                "content": {
                    "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
                    "type": "AdaptiveCard",
                    "version": "1.4",
                    "body": body,
                    "actions": actions,
                },
            }
        ],
    }


def deliver_teams_card(
    *,
    webhook_url: str,
    event_type: str,
    headline: str,
    summary: str,
    facts: list[tuple[str, str]],
    next_steps: list[str],
) -> dict[str, Any]:
    try:
        valid_url = validate_teams_webhook_url(webhook_url)
    except ValueError as exc:
        return {"ok": False, "provider": "teams", "status": "FAILED", "error": str(exc)}
    if not valid_url:
        return {"ok": True, "provider": "teams", "status": "LOGGED_ONLY", "error": ""}
    payload = build_teams_adaptive_card(
        event_type=event_type,
        headline=headline,
        summary=summary,
        facts=facts,
        next_steps=next_steps,
    )
    try:
        with httpx.Client(timeout=15.0) as client:
            resp = client.post(valid_url, headers={"Content-Type": "application/json"}, json=payload)
            if resp.status_code >= 400:
                return {"ok": False, "provider": "teams", "status": "FAILED", "error": f"Teams HTTP {resp.status_code}: {resp.text[:250]}"}
        return {"ok": True, "provider": "teams", "status": "SENT", "error": ""}
    except Exception as exc:
        return {"ok": False, "provider": "teams", "status": "FAILED", "error": str(exc)}


def send_and_log_teams(
    *,
    store: Any,
    owner_email: str,
    webhook_url: str,
    event_type: str,
    headline: str,
    summary: str,
    facts: list[tuple[str, str]],
    next_steps: list[str],
    mission_id: str | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    subject, body_text, _ = build_email_content(
        event_type=event_type, headline=headline, summary=summary, facts=facts, next_steps=next_steps
    )
    delivery = deliver_teams_card(
        webhook_url=webhook_url, event_type=event_type, headline=headline, summary=summary, facts=facts, next_steps=next_steps
    )
    log_doc = store.save_notification_log({
        "owner_email": owner_email.strip().lower(),
        "to_email": mask_webhook_url(webhook_url) or owner_email.strip().lower(),
        "mission_id": mission_id,
        "request_id": request_id,
        "channel": "teams",
        "event_type": event_type.upper(),
        "subject": subject,
        "body_text": body_text,
        "body_html": "",
        "status": delivery["status"],
        "provider": "teams",
        "error": delivery.get("error", ""),
    })
    return {**delivery, "notification": log_doc}


def deliver_signed_custom_webhook(
    *,
    webhook_url: str,
    hmac_secret: str,
    event_type: str,
    headline: str,
    summary: str,
    facts: list[tuple[str, str]],
    next_steps: list[str],
    mission_id: str | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Delivers an HMAC-SHA256 signed JSON webhook (for PagerDuty, Jira, ServiceNow, or internal automation)."""
    try:
        valid_url = validate_custom_webhook_url(webhook_url)
    except ValueError as exc:
        return {"ok": False, "provider": "custom_webhook", "status": "FAILED", "error": str(exc)}
    if not valid_url:
        return {"ok": True, "provider": "custom_webhook", "status": "LOGGED_ONLY", "error": ""}
    body_dict = {
        "source": "capacity-hunter",
        "event_type": event_type.upper(),
        "headline": headline,
        "summary": summary,
        "facts": {str(k): str(v) for k, v in facts},
        "next_steps": list(next_steps),
        "mission_id": mission_id,
        "request_id": request_id,
    }
    raw_bytes = json.dumps(body_dict, sort_keys=True, separators=(",", ":")).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if hmac_secret:
        sig = hmac.new(hmac_secret.encode("utf-8"), raw_bytes, hashlib.sha256).hexdigest()
        headers["X-Capacity-Hunter-Signature"] = f"sha256={sig}"
    try:
        with httpx.Client(timeout=15.0) as client:
            resp = client.post(valid_url, headers=headers, content=raw_bytes)
            if resp.status_code >= 400:
                return {"ok": False, "provider": "custom_webhook", "status": "FAILED", "error": f"Webhook HTTP {resp.status_code}"}
        return {"ok": True, "provider": "custom_webhook", "status": "SENT", "error": ""}
    except Exception as exc:
        return {"ok": False, "provider": "custom_webhook", "status": "FAILED", "error": str(exc)}


def send_and_log_notification(
    *,
    store: Any,
    owner_email: str,
    to_email: str,
    event_type: str,
    headline: str,
    summary: str,
    facts: list[tuple[str, str]],
    next_steps: list[str],
    mission_id: str | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """
    Unified multi-channel dispatcher for background hunt & FinOps idle alerts:
    Slack, Google Chat, Microsoft Teams, HMAC-signed Custom Webhook, and Email/Firestore.
    """
    slack_url, _ = resolve_slack_webhook(store, owner_email)
    gchat_url, _ = resolve_google_chat_webhook(store, owner_email)
    teams_url, _ = resolve_teams_webhook(store, owner_email)
    custom_url, custom_secret, _ = resolve_custom_webhook(store, owner_email)
    email_cfg = get_email_config_status()
    results: list[dict[str, Any]] = []

    if slack_url:
        results.append(
            send_and_log_slack(
                store=store,
                owner_email=owner_email,
                webhook_url=slack_url,
                event_type=event_type,
                headline=headline,
                summary=summary,
                facts=facts,
                next_steps=next_steps,
                mission_id=mission_id,
                request_id=request_id,
            )
        )

    if gchat_url:
        results.append(
            send_and_log_google_chat(
                store=store,
                owner_email=owner_email,
                webhook_url=gchat_url,
                event_type=event_type,
                headline=headline,
                summary=summary,
                facts=facts,
                next_steps=next_steps,
                mission_id=mission_id,
                request_id=request_id,
            )
        )

    if teams_url:
        results.append(
            send_and_log_teams(
                store=store,
                owner_email=owner_email,
                webhook_url=teams_url,
                event_type=event_type,
                headline=headline,
                summary=summary,
                facts=facts,
                next_steps=next_steps,
                mission_id=mission_id,
                request_id=request_id,
            )
        )

    if custom_url:
        c_deliv = deliver_signed_custom_webhook(
            webhook_url=custom_url,
            hmac_secret=custom_secret,
            event_type=event_type,
            headline=headline,
            summary=summary,
            facts=facts,
            next_steps=next_steps,
            mission_id=mission_id,
            request_id=request_id,
        )
        c_log = store.save_notification_log({
            "owner_email": owner_email.strip().lower(),
            "to_email": mask_webhook_url(custom_url),
            "mission_id": mission_id,
            "request_id": request_id,
            "channel": "custom_webhook",
            "event_type": event_type.upper(),
            "subject": headline,
            "body_text": summary,
            "body_html": "",
            "status": c_deliv["status"],
            "provider": "custom_webhook",
            "error": c_deliv.get("error", ""),
        })
        results.append({**c_deliv, "notification": c_log})

    if email_cfg["configured"] or not results:
        results.append(
            send_and_log_email(
                store=store,
                owner_email=owner_email,
                to_email=to_email,
                event_type=event_type,
                headline=headline,
                summary=summary,
                facts=facts,
                next_steps=next_steps,
                mission_id=mission_id,
                request_id=request_id,
            )
        )

    primary = results[0]
    return {
        "ok": all(r.get("ok") for r in results),
        "status": primary["status"],
        "provider": primary["provider"],
        "channels_delivered": [
            {"provider": r["provider"], "status": r["status"], "error": r.get("error", "")}
            for r in results
        ],
        "notification": primary["notification"],
    }
