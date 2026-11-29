from unittest import mock

import pytest

import main


@pytest.fixture
def client():
    main.app.testing = True
    return main.app.test_client()


@pytest.fixture
def upsert():
    with mock.patch.object(main.firestore.incidents, "upsert_incident", return_value="new-id") as m:
        yield m


@pytest.fixture
def publish():
    with mock.patch.object(main.incident_publisher, "publish_incident_by_id") as m:
        yield m


def as_admin(is_admin):
    user = mock.Mock(email="admin@example.test") if is_admin else None
    return mock.patch.multiple(
        main,
        _get_user=mock.Mock(return_value=user),
    ), mock.patch.object(main.firestore.admins, "is_admin", return_value=is_admin)


SELF_REPORT = {
    "type": "self_report",
    "incident_time": "2026-11-28",
    "incident_location": "CA",
    "abstract": "test",
}


def test_public_self_report_cannot_approve_or_publish_itself(client, upsert, publish):
    user_patch, admin_patch = as_admin(False)
    payload = dict(SELF_REPORT, self_report_status="approved", approved_by="me",
                   publish_status={"notification": "2026-01-01"})
    with user_patch, admin_patch:
        r = client.post("/incidents", json=payload)
    assert r.status_code == 201
    stored = upsert.call_args.kwargs["incident_data"]
    for field in ("self_report_status", "approved_by", "publish_status"):
        assert field not in stored
    # The publish hook still runs; it skips the report because it's "new".
    publish.assert_called_once_with("new-id")


def test_admin_approval_publishes_immediately(client, upsert, publish):
    user_patch, admin_patch = as_admin(True)
    payload = dict(SELF_REPORT, id="abc", self_report_status="approved", approved_by="admin")
    with user_patch, admin_patch:
        r = client.post("/incidents", json=payload)
    assert r.status_code == 201
    assert upsert.call_args.kwargs["incident_data"]["self_report_status"] == "approved"
    publish.assert_called_once_with("new-id")


def test_news_requires_admin(client, upsert, publish):
    user_patch, admin_patch = as_admin(False)
    with user_patch, admin_patch:
        r = client.post("/incidents", json={"type": "news", "incident_time": "2026-11-28",
                                            "incident_location": "CA", "abstract": "x"})
    assert r.status_code == 403
    upsert.assert_not_called()
    publish.assert_not_called()


def test_publish_failure_does_not_fail_the_request(client, upsert, publish):
    publish.side_effect = RuntimeError("expo down")
    user_patch, admin_patch = as_admin(True)
    with user_patch, admin_patch:
        r = client.post("/incidents", json=dict(SELF_REPORT, id="abc", self_report_status="approved"))
    assert r.status_code == 201
