"""Email alerts to admins when a new user self-report incident is submitted.

Supports two zero-dependency transports configured via environment variables
(for local development) or GCP Secret Manager secret ``self_report_email_config``
(JSON payload in App Engine):

1. Gmail / Google Workspace SMTP (recommended — free with a Google App Password):
   {
     "smtp_user": "alerts@1thing.org",
     "smtp_password": "<16-char Google App Password>",
     "smtp_host": "smtp.gmail.com",   # optional, default smtp.gmail.com
     "smtp_port": 587,                # optional, default 587
     "from": "alerts@1thing.org",     # optional, defaults to smtp_user
     "to": "lima@1thing.org"          # optional, defaults to lima@1thing.org
   }

2. Resend HTTP API:
   {
     "resend_api_key": "re_...",
     "from": "Hate Crime Tracker <alerts@1thing.org>",
     "to": "lima@1thing.org"
   }
"""
from email.message import EmailMessage
from functools import lru_cache
import html
import json
import os
import smtplib

import requests

DEFAULT_RECIPIENT = "lima@1thing.org"
DEFAULT_SMTP_HOST = "smtp.gmail.com"
DEFAULT_SMTP_PORT = 587
SECRET_ID = "self_report_email_config"
ADMIN_REVIEW_URL = "https://hatecrimetracker.1thing.org/admin/selfreport?status=new"


@lru_cache(maxsize=1)
def _load_config():
    """Load email config from env vars or GCP Secret Manager.

    Returns a dict (empty dict if not configured so callers can skip cleanly).
    """
    env_cfg = {}
    if os.environ.get("RESEND_API_KEY"):
        env_cfg["resend_api_key"] = os.environ["RESEND_API_KEY"]
    if os.environ.get("SMTP_USER") and os.environ.get("SMTP_PASSWORD"):
        env_cfg["smtp_user"] = os.environ["SMTP_USER"]
        env_cfg["smtp_password"] = os.environ["SMTP_PASSWORD"]
        if os.environ.get("SMTP_HOST"):
            env_cfg["smtp_host"] = os.environ["SMTP_HOST"]
        if os.environ.get("SMTP_PORT"):
            env_cfg["smtp_port"] = int(os.environ["SMTP_PORT"])
    if env_cfg:
        if os.environ.get("SELF_REPORT_NOTIFY_FROM"):
            env_cfg["from"] = os.environ["SELF_REPORT_NOTIFY_FROM"]
        if os.environ.get("SELF_REPORT_NOTIFY_TO"):
            env_cfg["to"] = os.environ["SELF_REPORT_NOTIFY_TO"]
        return env_cfg

    project = os.environ.get("GOOGLE_CLOUD_PROJECT")
    if not project:
        return {}

    try:
        from google.cloud import secretmanager

        client = secretmanager.SecretManagerServiceClient()
        name = f"projects/{project}/secrets/{SECRET_ID}/versions/latest"
        resp = client.access_secret_version(request={"name": name})
        raw = resp.payload.data.decode("utf-8").strip()
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except Exception as e:
        print(f"Self-report email notifier unavailable (secret {SECRET_ID}): {e}")
        return {}


def _build_email_content(incident_id, incident_data):
    location = str(incident_data.get("incident_location") or "Unknown")
    incident_time = str(incident_data.get("incident_time") or "Unknown")
    abstract = str(incident_data.get("abstract") or "").strip() or "(No description provided)"
    attachments = incident_data.get("attachments") or []
    attachment_count = len(attachments) if isinstance(attachments, list) else 0

    subject = f"[Hate Crime Tracker] New User Report ({location} - {incident_time})"

    text_body = (
        "A new user-reported incident has been submitted and is pending review.\n\n"
        f"Incident ID: {incident_id}\n"
        f"Location: {location}\n"
        f"Incident Date: {incident_time}\n"
        f"Attachments: {attachment_count}\n\n"
        f"Description:\n{abstract}\n\n"
        f"Review pending reports:\n{ADMIN_REVIEW_URL}\n"
    )

    esc_id = html.escape(str(incident_id))
    esc_loc = html.escape(location)
    esc_time = html.escape(incident_time)
    esc_abstract = html.escape(abstract).replace("\n", "<br>")
    esc_url = html.escape(ADMIN_REVIEW_URL, quote=True)

    html_body = (
        "<html><body style='font-family: -apple-system, BlinkMacSystemFont, sans-serif; color: #222; line-height: 1.5;'>"
        "<h2 style='margin-top: 0;'>New User-Reported Incident</h2>"
        "<p>A new self-report incident has been submitted and is pending review.</p>"
        "<table style='border-collapse: collapse; margin: 12px 0;'>"
        f"<tr><td style='padding: 4px 12px 4px 0; font-weight: bold;'>Incident ID:</td><td>{esc_id}</td></tr>"
        f"<tr><td style='padding: 4px 12px 4px 0; font-weight: bold;'>Location:</td><td>{esc_loc}</td></tr>"
        f"<tr><td style='padding: 4px 12px 4px 0; font-weight: bold;'>Date:</td><td>{esc_time}</td></tr>"
        f"<tr><td style='padding: 4px 12px 4px 0; font-weight: bold;'>Attachments:</td><td>{attachment_count}</td></tr>"
        "</table>"
        f"<p><strong>Description:</strong><br>{esc_abstract}</p>"
        f"<p style='margin-top: 20px;'><a href='{esc_url}' "
        "style='display: inline-block; background: #1677ff; color: #fff; text-decoration: none; "
        "padding: 10px 16px; border-radius: 6px; font-weight: 600;'>Review Pending Reports</a></p>"
        "</body></html>"
    )

    return subject, text_body, html_body


def _parse_recipients(to_value):
    if isinstance(to_value, list):
        recipients = [str(r).strip() for r in to_value if str(r).strip()]
    elif isinstance(to_value, str):
        recipients = [r.strip() for r in to_value.split(",") if r.strip()]
    else:
        recipients = []
    return recipients or [DEFAULT_RECIPIENT]


def _send_via_resend(cfg, recipients, subject, text_body, html_body):
    sender = cfg.get("from") or "Hate Crime Tracker <alerts@1thing.org>"
    resp = requests.post(
        "https://api.resend.com/emails",
        headers={
            "Authorization": f"Bearer {cfg['resend_api_key']}",
            "Content-Type": "application/json",
        },
        json={
            "from": sender,
            "to": recipients,
            "subject": subject,
            "text": text_body,
            "html": html_body,
        },
        timeout=10,
    )
    if not resp.ok:
        raise RuntimeError(f"Resend returned {resp.status_code}: {resp.text[:300]}")


def _send_via_smtp(cfg, recipients, subject, text_body, html_body):
    smtp_user = cfg["smtp_user"]
    smtp_password = cfg["smtp_password"]
    smtp_host = cfg.get("smtp_host") or DEFAULT_SMTP_HOST
    smtp_port = int(cfg.get("smtp_port") or DEFAULT_SMTP_PORT)
    sender = cfg.get("from") or smtp_user

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = ", ".join(recipients)
    msg.set_content(text_body)
    msg.add_alternative(html_body, subtype="html")

    with smtplib.SMTP(smtp_host, smtp_port, timeout=10) as server:
        server.starttls()
        server.login(smtp_user, smtp_password)
        server.send_message(msg)


def notify_new_self_report(incident_id, incident_data):
    """Send an email notification to admins for a newly submitted self-report.

    Returns True if an email was sent, False if email delivery is not configured.
    Raises on delivery failure so callers can log without failing the request.
    """
    cfg = _load_config()
    if not cfg:
        return False

    recipients = _parse_recipients(cfg.get("to"))
    subject, text_body, html_body = _build_email_content(incident_id, incident_data or {})

    if cfg.get("resend_api_key"):
        _send_via_resend(cfg, recipients, subject, text_body, html_body)
        return True

    if cfg.get("smtp_user") and cfg.get("smtp_password"):
        _send_via_smtp(cfg, recipients, subject, text_body, html_body)
        return True

    return False
