# Copyright 2018 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import calendar
from datetime import datetime, timedelta, date
import dateparser
import html
import json
from logging import error
from time import time
from urllib.parse import quote
from translate import (
    translate_incidents,
    clean_unused_translation,
    translate_incident_by_id,
    normalize_lang,
)

import google.oauth2.id_token
from flask import Flask, render_template, request, jsonify, make_response
from flask_cors import CORS
from google.auth.transport import Response, requests

import firestore.admins
from common import User
from firestore.incidents import deleteIncident, getIncidents, getStats, get_incident_by_id, update_user_report_contact
from firestore.tokens import add_token
import incident_publisher
import contact
from google.cloud.firestore_v1 import SERVER_TIMESTAMP


# [END gae_python3_datastore_store_and_fetch_user_times]
# [END gae_python38_datastore_store_and_fetch_user_times]
app = Flask(__name__)
# cors = CORS(app, resources={r"/*": {"origins": "*"}})
# Cache CORS preflight responses for 24h to avoid repeated OPTIONS round-trips.
cors = CORS(app, max_age=86400)
firebase_request_adapter = requests.Request()


def _json_response(payload, cacheable: bool = False):
    """Build a JSON response with appropriate HTTP caching headers.

    Public read-only responses get Cache-Control + ETag (supporting 304 Not
    Modified). Admin or uncached responses explicitly opt out of shared caching
    so private fields and unreviewed self-reports are never cached by proxies.
    """
    resp = jsonify(payload)
    if cacheable:
        resp.headers["Cache-Control"] = "public, max-age=300, stale-while-revalidate=3600"
        resp.add_etag()
        resp.make_conditional(request)
    else:
        resp.headers["Cache-Control"] = "private, no-store"
    return resp


def _check_is_admin(request) -> bool:
    user = _get_user(request)
    if not user or not firestore.admins.is_admin(user.email):
        raise PermissionError("Lack of permission")
    return True


def _is_admin(request) -> bool:
    try:
        return _check_is_admin(request)
    except PermissionError:
        return False


# Self-report statuses anyone may read. Everything else ("new", "rejected",
# "all") includes unreviewed submissions and is admin-only.
PUBLIC_SELF_REPORT_STATUSES = ("", "approved")

# Reporter contact details on self-reports. Only admins may see these.
PRIVATE_INCIDENT_FIELDS = ("contact_name", "email", "phone")

# Fields returned on public /incidents responses (strict allowlist).
# Excludes internal bookkeeping (publish_status, created_on, approved_on,
# parent, key), admin metadata (created_by, incident_source, approved_by,
# self_report_status, comment, reporter*), and reporter PII.
PUBLIC_INCIDENT_FIELDS = frozenset((
    "id",
    "type",
    "incident_time",
    "incident_location",
    "title",
    "title_translate",
    "abstract",
    "abstract_translate",
    "url",
    "donation_link",
    "police_tip_line",
    "help_the_victim",
    "attachments",
))

# Additional fields needed by the admin review & edit UIs. Still omits
# internal-only fields (publish_status, created_on, approved_on, parent, key).
ADMIN_INCIDENT_FIELDS = PUBLIC_INCIDENT_FIELDS | frozenset((
    "created_by",
    "incident_source",
    "self_report_status",
    "approved_by",
    "reviewer",
    "reporter_id",
    "reporter",
    "comment",
    "contact_name",
    "email",
    "phone",
))

# Optional fields omitted from JSON when None / "" / [] / {} to shrink payloads.
_OMIT_WHEN_EMPTY_FIELDS = frozenset((
    "title_translate",
    "abstract_translate",
    "url",
    "donation_link",
    "police_tip_line",
    "help_the_victim",
    "attachments",
    "approved_by",
    "reviewer",
    "reporter_id",
    "reporter",
    "comment",
    "contact_name",
    "email",
    "phone",
))


def _require_admin_for_status(request, self_report_status):
    if self_report_status not in PUBLIC_SELF_REPORT_STATUSES:
        _check_is_admin(request)


def _strip_private_fields(incidents):
    # Return copies: getIncidents results are cached and shared with admins.
    return [
        {k: v for k, v in incident.items() if k not in PRIVATE_INCIDENT_FIELDS}
        if isinstance(incident, dict) else incident
        for incident in incidents
    ]


def _project_incidents(incidents, is_admin: bool):
    """Return slimmed copies containing only fields used by the caller."""
    allowed = ADMIN_INCIDENT_FIELDS if is_admin else PUBLIC_INCIDENT_FIELDS
    projected = []
    for incident in incidents:
        if not isinstance(incident, dict):
            projected.append(incident)
            continue
        slim = {}
        for k, v in incident.items():
            if k not in allowed:
                continue
            if v is None:
                continue
            if k in _OMIT_WHEN_EMPTY_FIELDS and v in ("", [], {}):
                continue
            slim[k] = v
        projected.append(slim)
    return projected


@app.errorhandler(PermissionError)
def _handle_permission_error(e):
    return jsonify({"error": str(e)}), 403


def _get_lang(request) -> str:
    lang = (
        request.args.get("lang")
        if request.args.get("lang")
        else request.cookies.get("lang")
    )
    if lang is None:
        lang = "en"
    return lang


def _get_user(request) -> User:
    id_token = request.cookies.get("token")
    if not id_token and request.headers.get("Authorization"):
        [bearer, id_token] = request.headers.get("Authorization").split(" ")
        if bearer != "Bearer":
            raise ValueError("Bearer token expected")
    if id_token:
        try:
            claims = google.oauth2.id_token.verify_firebase_token(
                id_token, firebase_request_adapter
            )
            return User.from_dict(claims)
        except ValueError as exc:
            print(exc)
            pass
    return None


def _getCommonArgs():
    start = request.args.get(
        "start", (date.fromisoformat("2019-11-01")).strftime("%Y-%m-%d")
    )
    end = request.args.get("end", datetime.now().strftime("%Y-%m-%d"))
    state = request.args.get("state", "")
    type = request.args.get("type", "")
    self_report_status = request.args.get("self_report_status", "")
    start_row = request.args.get("start_row", "")
    # Default page_size matches what the web admin already sends explicitly.
    # The previous default of "10" silently truncated reads from clients that
    # don't send page_size (notably the old main-branch mobile app), making
    # `/incidents` look broken for them. The actual returned count is still
    # bounded by the date range and filters, so this isn't an unbounded read.
    page_size = request.args.get("page_size", "100000")
    return dateparser.parse(start), dateparser.parse(end), state, type, self_report_status, start_row, page_size


@app.route("/")
def root():
    start, end, state, type, self_report_status, start_row, page_size = _getCommonArgs()
    _require_admin_for_status(request, self_report_status)
    result = getIncidents(
        start, end, state, type, self_report_status,
        cursor=start_row or None, page_size=page_size,
    )
    # getIncidents returns {"incidents": [...], "pagination": {...}}, or
    # {"error": ...} for invalid filters.
    if isinstance(result, dict) and "error" in result:
        return jsonify(result), 400
    incidents = result.get("incidents", []) if isinstance(result, dict) else result
    return render_template(
        "index.html", incidents=incidents, current_user=_get_user(request)
    )


@app.route("/admin")
def admin():
    return render_template("admin.html")


@app.route("/isadmin")
def get_is_admin():
    return {"is_admin": _check_is_admin(request)}


@app.route("/incidents")
def get_incidents():
    start, end, state, type, self_report_status, cursor, page_size = _getCommonArgs()

    # Mirror the /stats override: if the caller didn't supply `start`, fall
    # back to "one year before end" instead of the project-wide
    # 2019-11-01 default. Reading ~7 years of incidents on every cold call
    # is wasteful — every active caller (web Home, admin tabs, mobile redux)
    # already passes an explicit start date. Anything that genuinely wants
    # everything since launch can pass `start=2019-11-01` explicitly.
    if "start" not in request.args:
        try:
            start = end.replace(year=end.year - 1)
        except ValueError:
            # end is Feb 29 on a leap year — prior year has no Feb 29.
            start = end.replace(year=end.year - 1, day=28)

    # Get direction from query params (default to forward)
    direction = request.args.get("direction", "forward")
    
    # Handle cursor from different sources
    cursor = request.args.get("cursor") or request.args.get("next_cursor") or request.args.get("prev_cursor")
    
    skip_cache = request.args.get("skip_cache", "false")
    
    try:
        page_size = int(page_size) if str(page_size).isdigit() and int(page_size) > 0 else 10
    except ValueError:
        page_size = 10
    
    # Unreviewed/rejected self-reports and cache flushes are admin-only.
    is_admin = _is_admin(request)
    if not is_admin and (
        skip_cache.lower() == "true"
        or self_report_status not in PUBLIC_SELF_REPORT_STATUSES
    ):
        raise PermissionError("Lack of permission")
    
    # Get incidents with pagination info
    result = getIncidents(start, end, state, type, self_report_status, cursor, direction, page_size, skip_cache.lower() == "true")
    
    # Check if it's an error response
    if isinstance(result, dict) and "error" in result:
        return jsonify(result), 400
    
    # Handle the response
    incidents = result.get("incidents", [])
    pagination = result.get("pagination", {})
    
    if not is_admin:
        incidents = _strip_private_fields(incidents)

    # Handle potential Sentinel type in the created_on field
    for incident in incidents:
        if isinstance(incident, dict) and 'created_on' in incident and incident['created_on'] == SERVER_TIMESTAMP:
            incident['created_on'] = None
    
    lang = _get_lang(request)
    
    # Translate incidents
    translated_incidents = translate_incidents(incidents, lang)
    clean_translated = clean_unused_translation(translated_incidents, lang)
    projected_incidents = _project_incidents(clean_translated, is_admin)
    
    is_public_cacheable = (
        not is_admin
        and skip_cache.lower() != "true"
        and self_report_status in PUBLIC_SELF_REPORT_STATUSES
        and ("lang" in request.args or not request.cookies.get("lang"))
    )

    return _json_response(
        {
            "incidents": projected_incidents,
            "pagination": pagination,
        },
        cacheable=is_public_cacheable,
    )


@app.route("/incidents/<id>", methods=["DELETE"])
def delete_incident(id):
    _check_is_admin(request)
    deleteIncident(id)
    return {"status": "success"}


@app.route("/incidents", methods=["POST"])
def upsert_incident():
    try:
        incident_data = request.get_json()
        if not incident_data:
            return jsonify({"error": "Invalid JSON payload."}), 400

        incident_type = incident_data.get("type")
        if incident_type not in ['news', 'self_report']:
            return jsonify({"error": "Incident 'type' must be 'news' or 'self_report'."}), 400

        # Admins are required to create 'news' incidents or update any existing incident
        if incident_type == 'news' or incident_data.get("id"):
            _check_is_admin(request)
        elif not _is_admin(request):
            # Public self-report submissions always start unreviewed; only
            # admins may set moderation or publishing state.
            for field in ("self_report_status", "approved_by", "approved_on", "publish_status"):
                incident_data.pop(field, None)

        incident_id = firestore.incidents.upsert_incident(incident_data=incident_data)

        # Pre-translate newly created or updated incidents into all supported
        # languages so web, mobile, and localized push notifications immediately
        # have fresh translations. Best-effort: never fail the request if Cloud
        # Translate is temporarily unavailable.
        try:
            translate_incident_by_id(incident_id)
        except Exception as e:
            print(f"Immediate translation failed for incident {incident_id}: {e}")

        # Notify subscribers right away when a news incident is added or a
        # self-report is approved. publish_incident skips anything not
        # publishable or already published, and the /publish_incidents cron
        # retries anything that fails here, so never fail the request on it.
        try:
            incident_publisher.publish_incident_by_id(incident_id)
        except Exception as e:
            print(f"Immediate publish failed for incident {incident_id}: {e}")

        return jsonify({
            "message": "Incident reported successfully.",
            "incident_id": str(incident_id)
        }), 201
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except PermissionError as e:
        return jsonify({"error": str(e)}), 403
    except Exception as e:
        print(f"Error in upsert_incident: {e}")
        return jsonify({"error": "An internal server error occurred."}), 500

@app.route("/incidents/<id>/contact", methods=["POST"])
def update_incident_contact(id):
    """
    Updates contact information for a self-reported incident.
    """
    try:
        contact_data = request.get_json()
        if not contact_data:
            return jsonify({"error": "Invalid JSON payload."}), 400

        updated_id = update_user_report_contact(id, contact_data)
        
        return jsonify({
            "message": "Contact information updated successfully.",
            "incident_id": updated_id
        }), 200
    except ValueError as e:
        return jsonify({"error": str(e)}), 404 # Not found or bad request
    except Exception as e:
        print(f"Error in update_incident_contact: {e}")
        return jsonify({"error": "An internal server error occurred."}), 500

def _aggregate_monthly_total(stats, state=None):
    monthly_total = {}
    for daily in stats:
        # Skip if state is specified and doesn't match
        if state and daily["incident_location"] != state:
            continue
        # Convert YYYY-MM-DD to YYYY-MM
        str_month = daily["key"][:7]
        # Store separate counts for news and self-report for frontend needs
        if str_month not in monthly_total:
            monthly_total[str_month] = {"news": 0, "self_report": 0}
        monthly_total[str_month]["news"] += daily["news"]
        monthly_total[str_month]["self_report"] += daily["self_report"]
    return monthly_total


@app.route("/stats")
def get_stats():
    # return
    # stats: [{"key": date, "value": count, "news": count, "self_report": count}] this is daily count filtered by state if needed
    # total: { "location": count } : total per state, not filtered by state
    # insight: { "location": {"news": count, "self_report": count} } : breakdown by type
    start_date, end_date, state, type, self_report_status, _, _ = _getCommonArgs()
    _require_admin_for_status(request, self_report_status)
    # If the caller didn't supply a `start`, _getCommonArgs falls back to the
    # project-wide default of 2019-11-01, which forces /stats to aggregate
    # ~7 years of incidents on every cold call. For /stats specifically that
    # is almost never what a viewer wants, so default to "one year before
    # end_date" by simply decrementing the year. /incidents and other
    # endpoints keep the wider default since callers (admin tools,
    # exporters) rely on it.
    if "start" not in request.args:
        try:
            start_date = end_date.replace(year=end_date.year - 1)
        except ValueError:
            # end_date is Feb 29 on a leap year — the previous year has no
            # Feb 29, so step back to Feb 28.
            start_date = end_date.replace(year=end_date.year - 1, day=28)
    str_start = start_date.strftime("%Y-%m-%d")
    str_end = end_date.strftime("%Y-%m-%d")

    # Use the type parameter from request instead of hardcoding "both"
    fullmonth_stats = getStats(
        start_date.replace(day=1),
        end_date.replace(day=calendar.monthrange(end_date.year, end_date.month)[1]),
        "",  # Empty state to get all states, this is by design
        type,  # Use the type filter from the request
        self_report_status  # Pass through any self_report_status filter
    )  # [{key(date), incident_location, news, self_report}]
    monthly_stats = _aggregate_monthly_total(fullmonth_stats, state)  # Pass state here for filtering
    
    # Initialize both total and insight dictionaries
    total = {}
    insight = {}  # New field for type breakdown
    
    # national data is by state and by date, merge all state per date, and calculate state total
    aggregated = {}
    for stat in fullmonth_stats:
        str_date = stat["key"]
        if str_date < str_start or str_date > str_end:
            continue

        # Sum news and self_report for total value
        value = stat["news"] + stat["self_report"]
        location = stat["incident_location"]
        
        # Always include in totals regardless of state filter
        total[location] = total.get(location, 0) + value
        
        # Initialize the insight object for this location if not exists
        if location not in insight:
            insight[location] = {"news": 0, "self_report": 0}
            
        # Count by type in insight - always include in totals regardless of state filter
        insight[location]["news"] += stat["news"] 
        insight[location]["self_report"] += stat["self_report"]
        
        # Only include in daily stats if matches state filter
        if not state or state == location:
            if str_date not in aggregated:
                aggregated[str_date] = {"news": 0, "self_report": 0}
            aggregated[str_date]["news"] += stat["news"]
            aggregated[str_date]["self_report"] += stat["self_report"]

    # Convert aggregated to the format expected by production - just key and value for backward compatibility
    stats = [{"key": k, "value": v["news"] + v["self_report"]} for k, v in sorted(aggregated.items(), reverse=True)]

    # Create monthly breakdown (detailed objects) and monthly stats (simple numbers for backward compatibility)
    monthly_breakdown = monthly_stats  # Keep the detailed object structure
    monthly_stats = {k: v["news"] + v["self_report"] for k, v in monthly_breakdown.items()}  # Convert to simple numbers

    # NEW EXTENSIBLE FIELDS - {Key : structure}
    # daily_statistics: key = date (e.g. "2023-01-17")
    daily_statistics = {}
    for date_key, counts in aggregated.items():
        daily_statistics[date_key] = {
            "news": counts["news"], 
            "self_report": counts["self_report"]
        }
    
    # monthly_statistics: key = month (e.g. "2022-05") 
    monthly_statistics = {}
    for month, breakdown in monthly_breakdown.items():
        monthly_statistics[month] = {
            "news": breakdown["news"],
            "self_report": breakdown["self_report"]
        }
    
    # insights: key = location (e.g. "CA")
    insights = {}
    for location, breakdown in insight.items():
        insights[location] = {
            "news": breakdown["news"],
            "self_report": breakdown["self_report"]
        }

    is_public_cacheable = (
        self_report_status in PUBLIC_SELF_REPORT_STATUSES
        and not request.headers.get("Authorization")
    )

    compact = request.args.get("compact", "").lower() in ("1", "true", "yes")
    if compact:
        payload = {
            "daily_statistics": daily_statistics,
            "monthly_statistics": monthly_statistics,
            "insights": insights,
        }
    else:
        payload = {
            # EXISTING FIELDS - Keep for production backward compatibility
            "stats": stats,
            "total": total,
            "monthly_stats": monthly_stats,

            # NEW EXTENSIBLE FIELDS - For new self-report feature
            "daily_statistics": daily_statistics,
            "monthly_statistics": monthly_statistics,
            "insights": insights,
        }

    return _json_response(payload, cacheable=is_public_cacheable)


@app.route("/publish_incidents")
def publish_incidents():

    # header = request.headers.get("X-CloudScheduler", None)
    # if not header:
    #     raise ValueError(
    #         "attempt to access cloud scheduler handler directly, "
    #         "missing custom X-CloudScheduler header"
    #     )

    result = incident_publisher.publish_incidents()
    return {"success": True, "result": result}


@app.route("/contact", methods=["POST"])
def contact_us():
    """Contact Us form from the apps; forwards to Mailchimp server-side."""
    data = request.get_json(silent=True) or {}
    try:
        contact.submit(data)
    except contact.InvalidContact as e:
        return jsonify({"error": str(e)}), 400
    except contact.ContactUnavailable as e:
        print(f"Contact form unavailable: {e}")
        return jsonify({"error": "Contact form is temporarily unavailable."}), 503
    except Exception as e:
        print(f"Error in contact_us: {e}")
        return jsonify({"error": "Could not send your message."}), 502
    return jsonify({"success": True}), 200


@app.route("/token", methods=["PUT"])
def register_token():
    payload = request.get_json() or {}
    deviceId = payload.get("deviceId", None)
    token = payload.get("token", None)
    raw_lang = payload.get("lang", None)
    if not deviceId:
        raise ValueError("No deviceId detected")
    if not token:
        raise ValueError("No token detected")

    lang = normalize_lang(raw_lang) if raw_lang else None
    res = add_token(deviceId, token, lang=lang)
    return {"success": True}


_ALLOWED_METRIC_PLATFORMS = {"ios", "android", "web"}


@app.route("/metrics/notification-open", methods=["POST"])
def record_notification_open():
    payload = request.get_json(silent=True) or {}
    incident_id = str(payload.get("incident_id") or "").strip()[:128]
    if not incident_id:
        return jsonify({"error": "Missing incident_id"}), 400

    raw_platform = str(payload.get("platform") or "").strip().lower()
    platform = raw_platform if raw_platform in _ALLOWED_METRIC_PLATFORMS else "unknown"
    lang = normalize_lang(payload.get("lang"))

    # Structured single-line JSON on stdout is parsed automatically into
    # jsonPayload by App Engine / Cloud Logging for log-based metrics.
    print(
        json.dumps(
            {
                "severity": "INFO",
                "event": "notification_open",
                "incident_id": incident_id,
                "platform": platform,
                "lang": lang,
            },
            separators=(",", ":"),
        ),
        flush=True,
    )
    return jsonify({"success": True}), 200

# Single-incident detail endpoint used by push notification deep links,
# shareable web incident pages (/incidents/<id>), and admin review.
# News incidents and approved self-reports are publicly readable (with PII and
# internal fields stripped); unreviewed/rejected self-reports return 404 to
# non-admins so their existence is not exposed.
@app.route('/incidents/<id>', methods=['GET'])
def get_incident(id):
    try:
        incident, code = get_incident_by_id(id)
        if code != 200:
            return jsonify(incident), code

        is_admin = _is_admin(request)
        doc_type = incident.get("type", "news")
        if doc_type == "self_report" and incident.get("self_report_status") != "approved" and not is_admin:
            return jsonify({"error": "Incident not found", "incident_id": id}), 404

        lang = _get_lang(request)
        translated = translate_incidents([incident], lang)
        cleaned = clean_unused_translation(translated, lang)
        projected = _project_incidents(cleaned, is_admin)[0]

        is_public_cacheable = (
            not is_admin
            and ("lang" in request.args or not request.cookies.get("lang"))
        )
        return _json_response(projected, cacheable=is_public_cacheable)
    except Exception as e:
        print(f"Error in get_incident endpoint: {str(e)}")
        return jsonify({"error": "Internal server error"}), 500


SITE_ORIGIN = "https://tracker.1thing.org"
DEFAULT_SHARE_IMAGE = f"{SITE_ORIGIN}/images/hatecrimetracker_image.png"
_VIDEO_EXTENSIONS = (".mp4", ".mov", ".m4v", ".avi", ".wmv", ".mkv", ".webm", ".3gp")


def _pick_share_image(incident: dict) -> str:
    """Return the first non-video attachment image URL, or the default banner."""
    attachments = incident.get("attachments")
    if isinstance(attachments, list):
        for url in attachments:
            if not isinstance(url, str) or not url.startswith(("http://", "https://")):
                continue
            path_part = url.split("?", 1)[0].lower()
            if not path_part.endswith(_VIDEO_EXTENSIONS):
                return url
    return DEFAULT_SHARE_IMAGE


def _pick_translated_field(incident: dict, field: str) -> str:
    translated = incident.get(f"{field}_translate")
    if isinstance(translated, dict):
        for val in translated.values():
            if val:
                return str(val)
    return str(incident.get(field) or "")


@app.route('/share/<id>', methods=['GET'])
def share_incident_preview(id):
    """Render dynamic Open Graph / Twitter Card meta tags for social crawlers
    (WeChat, X, LinkedIn, iMessage, Facebook) and redirect browsers to the
    canonical web detail page at /incidents/<id>.
    """
    canonical_url = f"{SITE_ORIGIN}/incidents/{quote(id, safe='')}"
    lang = _get_lang(request)
    if "lang" in request.args and lang:
        redirect_url = f"{canonical_url}?lang={quote(lang, safe='')}"
    else:
        redirect_url = canonical_url

    try:
        incident, code = get_incident_by_id(id)
    except Exception as e:
        print(f"Error in share_incident_preview: {e}")
        incident, code = None, 500

    if code != 200 or not isinstance(incident, dict):
        not_found_html = (
            "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
            "<title>Incident Not Found - Anti-Asian Hate Crime Tracker</title>"
            f"<meta http-equiv='refresh' content='0;url={html.escape(SITE_ORIGIN, quote=True)}'>"
            "</head><body>"
            f"<p>Incident not found. <a href='{html.escape(SITE_ORIGIN, quote=True)}'>Go to Anti-Asian Hate Crime Tracker</a></p>"
            "</body></html>"
        )
        resp = make_response(not_found_html, 404 if code == 404 else 500)
        resp.headers["Content-Type"] = "text/html; charset=utf-8"
        return resp

    doc_type = incident.get("type", "news")
    if doc_type == "self_report" and incident.get("self_report_status") != "approved":
        not_found_html = (
            "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
            "<title>Incident Not Found - Anti-Asian Hate Crime Tracker</title>"
            f"<meta http-equiv='refresh' content='0;url={html.escape(SITE_ORIGIN, quote=True)}'>"
            "</head><body>"
            f"<p>Incident not found. <a href='{html.escape(SITE_ORIGIN, quote=True)}'>Go to Anti-Asian Hate Crime Tracker</a></p>"
            "</body></html>"
        )
        resp = make_response(not_found_html, 404)
        resp.headers["Content-Type"] = "text/html; charset=utf-8"
        return resp

    translated = translate_incidents([incident], lang)
    cleaned = clean_unused_translation(translated, lang)
    projected = _project_incidents(cleaned, False)[0]

    raw_title = _pick_translated_field(projected, "title").strip()
    if not raw_title:
        raw_title = "User Reported Incident" if doc_type == "self_report" else "Incident Report"
    full_title = f"{raw_title} - Anti-Asian Hate Crime Tracker"

    raw_desc = _pick_translated_field(projected, "abstract").strip()
    if not raw_desc:
        raw_desc = "Track and report anti-Asian hate crimes and incidents across North America."
    if len(raw_desc) > 220:
        raw_desc = raw_desc[:217].rstrip() + "..."

    image_url = _pick_share_image(projected)

    esc_title = html.escape(full_title, quote=True)
    esc_desc = html.escape(raw_desc, quote=True)
    esc_canonical = html.escape(canonical_url, quote=True)
    esc_redirect = html.escape(redirect_url, quote=True)
    esc_image = html.escape(image_url, quote=True)

    page_html = f"""<!doctype html>
<html lang="{html.escape(lang or 'en', quote=True)}">
<head>
  <meta charset="utf-8" />
  <title>{esc_title}</title>
  <meta name="description" content="{esc_desc}" />
  <link rel="canonical" href="{esc_canonical}" />
  <meta property="og:type" content="article" />
  <meta property="og:site_name" content="Anti-Asian Hate Crime Tracker" />
  <meta property="og:title" content="{esc_title}" />
  <meta property="og:description" content="{esc_desc}" />
  <meta property="og:url" content="{esc_canonical}" />
  <meta property="og:image" content="{esc_image}" />
  <meta name="twitter:card" content="summary_large_image" />
  <meta name="twitter:site" content="@1Thing_Org" />
  <meta name="twitter:title" content="{esc_title}" />
  <meta name="twitter:description" content="{esc_desc}" />
  <meta name="twitter:image" content="{esc_image}" />
  <meta http-equiv="refresh" content="0;url={esc_redirect}" />
</head>
<body>
  <p>Redirecting to <a href="{esc_redirect}">{esc_title}</a>...</p>
  <script>window.location.replace({redirect_url!r});</script>
</body>
</html>"""

    resp = make_response(page_html, 200)
    resp.headers["Content-Type"] = "text/html; charset=utf-8"
    resp.headers["Cache-Control"] = "public, max-age=300"
    return resp


if __name__ == "__main__":
    # This is used when running locally only. When deploying to Google App
    # Engine, a webserver process such as Gunicorn will serve the app. This
    # can be configured by adding an `entrypoint` to app.yaml.

    # Flask's development server will automatically serve static files in
    # the "static" directory. See:
    # http://flask.pocoo.org/docs/1.0/quickstart/#static-files. Once deployed,
    # App Engine itself will serve those files as configured in app.yaml.

    app.run(host="0.0.0.0", port=8088, debug=True)
    # run on 0.0.0.0 for easy access for the development
