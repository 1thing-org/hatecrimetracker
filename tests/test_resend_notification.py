from datetime import timedelta
from unittest import mock

import pytest

import incident_publisher
import main
from tests.test_notifications import FakeIncident, NOW, push, run_publish, token  # noqa: F401


@pytest.fixture
def client():
    main.app.testing = True
    return main.app.test_client()


def as_admin(is_admin):
    user = mock.Mock(email="admin@example.test") if is_admin else None
    return mock.patch.object(main, "_get_user", return_value=user), \
        mock.patch.object(main.firestore.admins, "is_admin", return_value=is_admin)


@pytest.mark.parametrize("result, status", [(True, 200), (False, 502), (None, 404)])
def test_admin_can_resend(client, result, status):
    user_patch, admin_patch = as_admin(True)
    with user_patch, admin_patch, \
         mock.patch.object(main.incident_publisher, "resend_notification", return_value=result) as resend:
        r = client.post("/incidents/abc/notify")
    assert r.status_code == status
    resend.assert_called_once_with("abc")


def test_non_admin_cannot_resend(client):
    user_patch, admin_patch = as_admin(False)
    with user_patch, admin_patch, \
         mock.patch.object(main.incident_publisher, "resend_notification") as resend:
        r = client.post("/incidents/abc/notify")
    assert r.status_code == 403
    resend.assert_not_called()


def test_resend_ignores_previous_send_and_reaches_new_devices(push):  # noqa: F811
    incident = FakeIncident(created_on=NOW, publish_status={"notification": NOW})
    tokens = [
        token("old", "ExponentPushToken[old]", NOW - timedelta(days=1)),
        token("new", "ExponentPushToken[new]", NOW + timedelta(days=1)),
    ]
    with mock.patch.object(incident_publisher.Incident, "collection") as coll, \
         mock.patch.object(incident_publisher, "PushNotification", return_value=push):
        coll.get.return_value = incident
        result, sent, _ = run_publish_via_resend(push, incident, tokens)
    assert result is True
    assert sorted(m.to for m in sent) == ["ExponentPushToken[new]", "ExponentPushToken[old]"]
    assert incident.saved == 1


def run_publish_via_resend(pn, incident, tokens):
    from social_media_publishers import notification
    with mock.patch.object(notification.Token, "collection") as coll, \
         mock.patch.object(notification, "delete_token") as delete:
        coll.fetch.return_value = tokens
        result = incident_publisher.resend_notification("inc-1")
    sent = [m for call in pn.push_client.publish_multiple.call_args_list for m in call.args[0]]
    return result, sent, delete


def test_resend_skips_unapproved_self_report():
    incident = FakeIncident(type="self_report", self_report_status="new")
    with mock.patch.object(incident_publisher.Incident, "collection") as coll, \
         mock.patch.object(incident_publisher, "PushNotification") as pn:
        coll.get.return_value = incident
        assert incident_publisher.resend_notification("inc-1") is None
    pn.assert_not_called()
