from datetime import datetime, timezone

from firestore.incidents import Incident

SITE_URL = "https://hatecrimetracker.1thing.org"

# Social media posting was off from mid-2023 until this date. Only
# incidents created (or, for self-reports, approved) after it are posted,
# so turning the publishers back on doesn't post the whole backlog.
SOCIAL_PUBLISH_SINCE = datetime(2026, 11, 30)


def as_naive_utc(value):
    """Firestore returns tz-aware datetimes; older code stored naive UTC.
    Normalize so the two can be compared."""
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def publish_reference_time(incident):
    """When an incident became public: approval time for self-reports,
    creation time otherwise."""
    approved_on = as_naive_utc(getattr(incident, "approved_on", None))
    if incident.type == "self_report" and approved_on:
        return approved_on
    return as_naive_utc(incident.created_on)


def incident_url(incident) -> str:
    incident_id = getattr(incident, "id", None)
    if not incident_id and hasattr(incident, "to_dict"):
        incident_id = (incident.to_dict() or {}).get("id")
    if incident_id:
        return f"{SITE_URL}/incidents/{incident_id}"
    return SITE_URL


def incident_title(incident) -> str:
    if incident.title:
        return incident.title
    location = incident.incident_location or ""
    if incident.type == "self_report":
        return f"New user-reported incident{' in ' + location if location else ''}"
    return f"New incident{' in ' + location if location else ''}"


def truncate(text: str, limit: int) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[: max(limit - 1, 0)].rstrip() + "…"


class Publisher:
    # Incidents that became public before this time are skipped (None = no limit).
    published_since = None

    # return None if the publish action failed
    def publish(self, incident: Incident) -> datetime:
        return None
