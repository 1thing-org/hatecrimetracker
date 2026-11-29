from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

import pytest
from exponent_server_sdk import PushTicket

import incident_publisher
from social_media_publishers import notification
from social_media_publishers.notification import PushNotification


NOW = datetime(2026, 11, 29, 12, 0, 0)


class FakeIncident:
    def __init__(self, **kw):
        self.id = kw.pop("id", "inc-1")
        self.type = kw.pop("type", "news")
        self.self_report_status = kw.pop("self_report_status", "new")
        self.title = kw.pop("title", None)
        self.abstract = kw.pop("abstract", "Something happened.")
        self.incident_location = kw.pop("incident_location", "CA")
        self.created_on = kw.pop("created_on", NOW)
        self.approved_on = kw.pop("approved_on", None)
        self.publish_status = kw.pop("publish_status", {"notification": None})
        self.saved = 0
        assert not kw, kw

    def to_dict(self):
        return {"id": self.id}

    def save(self):
        self.saved += 1


def token(doc_id, tok, registered_at=None):
    return SimpleNamespace(id=doc_id, token=tok, registered_at=registered_at)


def ok_ticket(msg):
    return PushTicket(push_message=msg, status="ok", message="", details=None, id="t")


def unregistered_ticket(msg):
    return PushTicket(
        push_message=msg, status="error", message="not registered",
        details={"error": "DeviceNotRegistered"}, id=None,
    )


# ---------------------------------------------------------------- publishing gate

@pytest.mark.parametrize(
    "type_, status, expected",
    [
        ("news", "new", True),  # news has no review gate
        (None, "new", True),  # legacy docs without a type are news
        ("self_report", "approved", True),
        ("self_report", "new", False),
        ("self_report", "rejected", False),
    ],
)
def test_is_publishable(type_, status, expected):
    assert incident_publisher.is_publishable(FakeIncident(type=type_, self_report_status=status)) is expected


def test_unapproved_self_report_is_not_marked_published():
    publisher = mock.Mock()
    incident = FakeIncident(type="self_report", self_report_status="new")
    assert incident_publisher.publish_incident(incident, {"notification": publisher}) == (0, 0)
    publisher.publish.assert_not_called()
    assert incident.publish_status == {"notification": None}
    assert incident.saved == 0


def test_approved_self_report_is_published_once():
    publisher = mock.Mock()
    publisher.publish.return_value = NOW
    incident = FakeIncident(type="self_report", self_report_status="approved")
    assert incident_publisher.publish_incident(incident, {"notification": publisher}) == (1, 0)
    assert incident.publish_status["notification"] == NOW
    assert incident.saved == 1
    # A second run (cron after the immediate trigger) doesn't resend.
    assert incident_publisher.publish_incident(incident, {"notification": publisher}) == (0, 0)
    assert publisher.publish.call_count == 1


def test_failed_publish_is_retried_later():
    publisher = mock.Mock()
    publisher.publish.return_value = None
    incident = FakeIncident()
    assert incident_publisher.publish_incident(incident, {"notification": publisher}) == (0, 1)
    assert incident.publish_status == {"notification": None}


# ---------------------------------------------------------------- push messages

@pytest.fixture
def push():
    with mock.patch.object(notification, "PushClient") as client_cls:
        pn = PushNotification()
        pn.push_client = client_cls.return_value
        pn.push_client.publish_multiple.side_effect = lambda msgs: [ok_ticket(m) for m in msgs]
        yield pn


def run_publish(pn, incident, tokens):
    with mock.patch.object(notification.Token, "collection") as coll, \
         mock.patch.object(notification, "delete_token") as delete:
        coll.fetch.return_value = tokens
        result = pn.publish(incident)
    sent = [m for call in pn.push_client.publish_multiple.call_args_list for m in call.args[0]]
    return result, sent, delete


def test_only_devices_registered_before_the_incident_are_notified(push):
    incident = FakeIncident(created_on=NOW)
    tokens = [
        token("ios-old", "ExponentPushToken[old]", NOW - timedelta(days=3)),
        token("ios-legacy", "ExponentPushToken[legacy]", None),  # predates registered_at
        token("ios-new", "ExponentPushToken[new]", NOW + timedelta(minutes=5)),
        token("android-undefined", "None"),  # junk saved by old app builds
    ]
    result, sent, _ = run_publish(push, incident, tokens)
    assert result is not None
    assert sorted(m.to for m in sent) == ["ExponentPushToken[legacy]", "ExponentPushToken[old]"]


def test_tz_aware_firestore_timestamps_compare_with_naive(push):
    incident = FakeIncident(created_on=NOW.replace(tzinfo=timezone.utc))
    tokens = [token("ios-a", "ExponentPushToken[a]", NOW - timedelta(hours=1))]
    _, sent, _ = run_publish(push, incident, tokens)
    assert [m.to for m in sent] == ["ExponentPushToken[a]"]


def test_approved_self_report_reaches_devices_registered_before_approval(push):
    incident = FakeIncident(
        type="self_report", self_report_status="approved",
        created_on=NOW - timedelta(days=2), approved_on=NOW,
    )
    tokens = [token("ios-mid", "ExponentPushToken[mid]", NOW - timedelta(days=1))]
    _, sent, _ = run_publish(push, incident, tokens)
    assert [m.to for m in sent] == ["ExponentPushToken[mid]"]


def test_message_content(push):
    news = FakeIncident(id="n1", title="Attack in SF", abstract="x" * 500)
    _, sent, _ = run_publish(push, news, [token("ios-a", "ExponentPushToken[a]")])
    msg = sent[0]
    assert msg.title == "Attack in SF"
    assert len(msg.body) == notification.MAX_BODY_CHARS and msg.body.endswith("…")
    assert msg.data == {"incident_id": "n1", "type": "news"}

    push.push_client.publish_multiple.reset_mock()
    report = FakeIncident(id="s1", type="self_report", self_report_status="approved", title=None, incident_location="NY")
    _, sent, _ = run_publish(push, report, [token("ios-a", "ExponentPushToken[a]")])
    assert sent[0].title == "New user-reported incident in NY"
    assert sent[0].data == {"incident_id": "s1", "type": "self_report"}


def test_unregistered_devices_are_removed(push):
    push.push_client.publish_multiple.side_effect = lambda msgs: [
        unregistered_ticket(m) if m.to.endswith("[gone]") else ok_ticket(m) for m in msgs
    ]
    tokens = [token("ios-a", "ExponentPushToken[a]"), token("ios-gone", "ExponentPushToken[gone]")]
    result, _, delete = run_publish(push, FakeIncident(), tokens)
    assert result is not None
    delete.assert_called_once_with("ios-gone")


def test_no_devices_counts_as_done(push):
    result, sent, _ = run_publish(push, FakeIncident(), [])
    assert result is not None and sent == []


def test_expo_outage_returns_none_so_cron_retries(push):
    from exponent_server_sdk import PushServerError
    push.push_client.publish_multiple.side_effect = PushServerError("boom", mock.Mock(), response_data={})
    result, _, _ = run_publish(push, FakeIncident(), [token("ios-a", "ExponentPushToken[a]")])
    assert result is None
