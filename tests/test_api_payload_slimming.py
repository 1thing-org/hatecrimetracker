from unittest import mock

import pytest

import main


@pytest.fixture
def client():
    main.app.testing = True
    return main.app.test_client()


def _as_admin(is_admin):
    user = mock.Mock(email="admin@example.test") if is_admin else None
    return (
        mock.patch.multiple(main, _get_user=mock.Mock(return_value=user)),
        mock.patch.object(main.firestore.admins, "is_admin", return_value=is_admin),
    )


def _full_incident():
    return {
        "id": "inc-1",
        "key": "incident/inc-1",
        "type": "news",
        "incident_time": "2026-11-01T00:00:00Z",
        "incident_location": "CA",
        "title": "Headline",
        "title_translate": {"zh-CN": "标题", "ko": "제목"},
        "abstract": "Summary",
        "abstract_translate": {"zh-CN": "摘要", "ko": ""},
        "url": "https://example.com/news/1",
        "donation_link": "",
        "police_tip_line": None,
        "help_the_victim": "Call local hotline",
        "attachments": [],
        "publish_status": {
            "twitter": "2026-11-01T01:00:00Z",
            "linkedin": "2026-11-01T01:00:00Z",
            "notification": "2026-11-01T01:00:00Z",
        },
        "created_on": "2026-11-01T00:10:00Z",
        "created_by": "editor@1thing.org",
        "incident_source": "MANUAL",
        "self_report_status": "new",
        "approved_by": "reviewer@1thing.org",
        "approved_on": "2026-11-01T00:20:00Z",
        "parent": None,
        "comment": "internal note",
        "contact_name": "Jane Doe",
        "email": "jane@example.com",
        "phone": "555-0100",
    }


def test_public_incidents_en_strips_unused_internal_admin_and_empty_fields(client):
    cached_doc = _full_incident()
    sample = {
        "incidents": [cached_doc],
        "pagination": {"has_next": False, "has_prev": False, "count": 1},
    }
    user_patch, admin_patch = _as_admin(False)
    with user_patch, admin_patch, mock.patch.object(main, "getIncidents", return_value=sample):
        r = client.get("/incidents?start=2026-01-01&end=2026-12-01&lang=en&self_report_status=approved")

    assert r.status_code == 200
    items = r.get_json()["incidents"]
    assert len(items) == 1
    item = items[0]

    # Required display fields & non-empty optional fields are preserved
    assert item == {
        "id": "inc-1",
        "type": "news",
        "incident_time": "2026-11-01T00:00:00Z",
        "incident_location": "CA",
        "title": "Headline",
        "abstract": "Summary",
        "url": "https://example.com/news/1",
        "help_the_victim": "Call local hotline",
    }

    # Cached original document must remain untouched
    assert "publish_status" in cached_doc
    assert cached_doc["contact_name"] == "Jane Doe"


def test_public_incidents_non_en_keeps_only_requested_non_empty_translation(client):
    cached_doc = _full_incident()
    sample = {
        "incidents": [cached_doc],
        "pagination": {"has_next": False, "has_prev": False, "count": 1},
    }
    user_patch, admin_patch = _as_admin(False)
    with user_patch, admin_patch, \
         mock.patch.object(main, "getIncidents", return_value=sample), \
         mock.patch.object(main, "translate_incidents", side_effect=lambda docs, lang: docs):
        r_zh = client.get("/incidents?start=2026-01-01&end=2026-12-01&lang=zh-CN&self_report_status=approved")
        r_ko = client.get("/incidents?start=2026-01-01&end=2026-12-01&lang=ko&self_report_status=approved")

    zh_item = r_zh.get_json()["incidents"][0]
    assert zh_item["title_translate"] == {"zh-CN": "标题"}
    assert zh_item["abstract_translate"] == {"zh-CN": "摘要"}

    ko_item = r_ko.get_json()["incidents"][0]
    assert ko_item["title_translate"] == {"ko": "제목"}
    # Empty Korean abstract translation is omitted so clients fall back to English abstract
    assert "abstract_translate" not in ko_item


def test_admin_incidents_keeps_review_and_contact_fields_but_drops_internal_fields(client):
    cached_doc = _full_incident()
    cached_doc["attachments"] = ["https://storage.googleapis.com/bucket/a.jpg"]
    sample = {
        "incidents": [cached_doc],
        "pagination": {"has_next": False, "has_prev": False, "count": 1},
    }
    user_patch, admin_patch = _as_admin(True)
    with user_patch, admin_patch, mock.patch.object(main, "getIncidents", return_value=sample):
        r = client.get("/incidents?start=2026-01-01&end=2026-12-01&lang=en&self_report_status=all")

    assert r.status_code == 200
    item = r.get_json()["incidents"][0]

    # Admin-required fields are preserved
    assert item["created_by"] == "editor@1thing.org"
    assert item["self_report_status"] == "new"
    assert item["approved_by"] == "reviewer@1thing.org"
    assert item["comment"] == "internal note"
    assert item["contact_name"] == "Jane Doe"
    assert item["email"] == "jane@example.com"
    assert item["phone"] == "555-0100"
    assert item["attachments"] == ["https://storage.googleapis.com/bucket/a.jpg"]

    # Internal-only & empty fields are dropped even for admins
    for dropped in ("publish_status", "created_on", "approved_on", "parent", "key", "donation_link", "police_tip_line", "title_translate", "abstract_translate"):
        assert dropped not in item


def test_stats_compact_omits_legacy_duplicate_fields(client):
    sample_stats = [
        {"key": "2026-11-01", "incident_location": "CA", "news": 2, "self_report": 1}
    ]
    with mock.patch.object(main, "getStats", return_value=sample_stats):
        r_compact = client.get("/stats?start=2026-01-01&end=2026-12-01&self_report_status=approved&compact=true")
        r_legacy = client.get("/stats?start=2026-01-01&end=2026-12-01&self_report_status=approved")

    assert r_compact.status_code == 200
    compact_data = r_compact.get_json()
    assert set(compact_data.keys()) == {"daily_statistics", "monthly_statistics", "insights"}

    assert r_legacy.status_code == 200
    legacy_data = r_legacy.get_json()
    assert set(legacy_data.keys()) == {
        "stats",
        "total",
        "monthly_stats",
        "daily_statistics",
        "monthly_statistics",
        "insights",
    }
