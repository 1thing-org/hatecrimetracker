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


def _sample_news():
    return {
        "id": "news-1",
        "type": "news",
        "incident_time": "2026-11-15T00:00:00Z",
        "incident_location": "CA",
        "title": "News Headline",
        "title_translate": {"zh-CN": "中文标题"},
        "abstract": "English abstract",
        "abstract_translate": {"zh-CN": "中文摘要"},
        "url": "https://example.com/article",
        "publish_status": {"twitter": "2026-11-15"},
        "created_by": "editor@1thing.org",
        "created_on": "2026-11-15",
    }


def _sample_self_report(status):
    return {
        "id": "sr-1",
        "type": "self_report",
        "self_report_status": status,
        "incident_time": "2026-11-20T00:00:00Z",
        "incident_location": "NY",
        "abstract": "Reported incident",
        "attachments": ["https://storage.googleapis.com/bucket/photo.jpg"],
        "contact_name": "Jane Doe",
        "email": "jane@example.com",
        "phone": "555-0100",
        "approved_by": "admin@1thing.org",
        "publish_status": {"notification": "2026-11-20"},
    }


def test_public_can_read_news_incident_with_cache_and_etag(client):
    user_patch, admin_patch = _as_admin(False)
    with user_patch, admin_patch, \
         mock.patch.object(main, "get_incident_by_id", return_value=(_sample_news(), 200)):
        r1 = client.get("/incidents/news-1?lang=en")
        assert r1.status_code == 200
        assert "public" in r1.headers.get("Cache-Control", "")
        etag = r1.headers.get("ETag")
        assert etag
        data = r1.get_json()
        assert data == {
            "id": "news-1",
            "type": "news",
            "incident_time": "2026-11-15T00:00:00Z",
            "incident_location": "CA",
            "title": "News Headline",
            "abstract": "English abstract",
            "url": "https://example.com/article",
        }

        r2 = client.get("/incidents/news-1?lang=en", headers={"If-None-Match": etag})
        assert r2.status_code == 304


def test_public_can_read_translated_incident(client):
    user_patch, admin_patch = _as_admin(False)
    with user_patch, admin_patch, \
         mock.patch.object(main, "get_incident_by_id", return_value=(_sample_news(), 200)), \
         mock.patch.object(main, "translate_incidents", side_effect=lambda docs, lang: docs):
        r = client.get("/incidents/news-1?lang=zh-CN")
    assert r.status_code == 200
    data = r.get_json()
    assert data["title_translate"] == {"zh-CN": "中文标题"}
    assert data["abstract_translate"] == {"zh-CN": "中文摘要"}


def test_public_can_read_approved_self_report_without_pii(client):
    user_patch, admin_patch = _as_admin(False)
    with user_patch, admin_patch, \
         mock.patch.object(main, "get_incident_by_id", return_value=(_sample_self_report("approved"), 200)):
        r = client.get("/incidents/sr-1?lang=en")
    assert r.status_code == 200
    data = r.get_json()
    assert data["id"] == "sr-1"
    assert data["type"] == "self_report"
    assert data["attachments"] == ["https://storage.googleapis.com/bucket/photo.jpg"]
    for private_key in ("contact_name", "email", "phone", "approved_by", "publish_status"):
        assert private_key not in data


@pytest.mark.parametrize("status", ["new", "rejected"])
def test_public_cannot_read_unapproved_self_report(client, status):
    user_patch, admin_patch = _as_admin(False)
    with user_patch, admin_patch, \
         mock.patch.object(main, "get_incident_by_id", return_value=(_sample_self_report(status), 200)):
        r = client.get("/incidents/sr-1?lang=en")
    assert r.status_code == 404


def test_admin_can_read_unapproved_self_report_with_pii_and_no_store(client):
    user_patch, admin_patch = _as_admin(True)
    with user_patch, admin_patch, \
         mock.patch.object(main, "get_incident_by_id", return_value=(_sample_self_report("new"), 200)):
        r = client.get("/incidents/sr-1?lang=en")
    assert r.status_code == 200
    assert r.headers.get("Cache-Control") == "private, no-store"
    data = r.get_json()
    assert data["contact_name"] == "Jane Doe"
    assert data["email"] == "jane@example.com"
    assert data["phone"] == "555-0100"
    assert "publish_status" not in data


def test_missing_incident_returns_404(client):
    user_patch, admin_patch = _as_admin(False)
    with user_patch, admin_patch, \
         mock.patch.object(main, "get_incident_by_id", return_value=({"error": "Report ID not found"}, 404)):
        r = client.get("/incidents/does-not-exist?lang=en")
    assert r.status_code == 404
