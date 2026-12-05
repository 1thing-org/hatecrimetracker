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


def test_public_incidents_sets_cache_control_and_etag_304(client):
    sample = {
        "incidents": [
            {
                "id": "1",
                "type": "news",
                "title": "Headline",
                "abstract": "Summary",
                "incident_location": "CA",
                "incident_time": "2026-11-01",
            }
        ],
        "pagination": {"has_next": False, "has_prev": False, "count": 1},
    }
    user_patch, admin_patch = _as_admin(False)
    with user_patch, admin_patch, mock.patch.object(main, "getIncidents", return_value=sample):
        r1 = client.get("/incidents?start=2026-01-01&end=2026-12-01&lang=en&self_report_status=approved")
        assert r1.status_code == 200
        assert "public" in r1.headers.get("Cache-Control", "")
        etag = r1.headers.get("ETag")
        assert etag

        r2 = client.get(
            "/incidents?start=2026-01-01&end=2026-12-01&lang=en&self_report_status=approved",
            headers={"If-None-Match": etag},
        )
        assert r2.status_code == 304


def test_admin_incidents_is_not_publicly_cached(client):
    sample = {
        "incidents": [
            {
                "id": "2",
                "type": "self_report",
                "abstract": "Private",
                "contact_name": "Jane",
                "email": "jane@example.com",
            }
        ],
        "pagination": {"has_next": False, "has_prev": False, "count": 1},
    }
    user_patch, admin_patch = _as_admin(True)
    with user_patch, admin_patch, mock.patch.object(main, "getIncidents", return_value=sample):
        r = client.get("/incidents?start=2026-01-01&end=2026-12-01&lang=en&self_report_status=new")
        assert r.status_code == 200
        assert r.headers.get("Cache-Control") == "private, no-store"


def test_public_stats_sets_cache_control_and_etag_304(client):
    sample_stats = [
        {"key": "2026-11-01", "incident_location": "CA", "news": 2, "self_report": 1}
    ]
    with mock.patch.object(main, "getStats", return_value=sample_stats):
        r1 = client.get("/stats?start=2026-01-01&end=2026-12-01&self_report_status=approved")
        assert r1.status_code == 200
        assert "public" in r1.headers.get("Cache-Control", "")
        etag = r1.headers.get("ETag")
        assert etag

        r2 = client.get(
            "/stats?start=2026-01-01&end=2026-12-01&self_report_status=approved",
            headers={"If-None-Match": etag},
        )
        assert r2.status_code == 304


def test_cors_preflight_sets_max_age(client):
    r = client.options(
        "/incidents",
        headers={
            "Origin": "https://hatecrimetracker.1thing.org",
            "Access-Control-Request-Method": "POST",
        },
    )
    assert r.headers.get("Access-Control-Max-Age") == "86400"
