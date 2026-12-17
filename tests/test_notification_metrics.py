import json
from types import SimpleNamespace
from unittest import mock

from exponent_server_sdk import PushTicket

import main
from social_media_publishers.notification import PushNotification


def test_notification_open_metric_logs_structured_json(capsys):
    client = main.app.test_client()
    resp = client.post(
        "/metrics/notification-open",
        json={"incident_id": "inc-42", "platform": "iOS", "lang": "zh-Hans-US"},
    )
    assert resp.status_code == 200
    assert resp.get_json() == {"success": True}

    out = capsys.readouterr().out.strip().splitlines()
    payload = json.loads(out[-1])
    assert payload == {
        "severity": "INFO",
        "event": "notification_open",
        "incident_id": "inc-42",
        "platform": "ios",
        "lang": "zh-CN",
    }


def test_notification_open_metric_normalizes_unknown_platform_and_rejects_missing_id(capsys):
    client = main.app.test_client()
    bad = client.post("/metrics/notification-open", json={"platform": "android"})
    assert bad.status_code == 400

    resp = client.post(
        "/metrics/notification-open",
        json={"incident_id": "inc-99", "platform": "weird-os", "lang": ""},
    )
    assert resp.status_code == 200
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["platform"] == "unknown"
    assert payload["lang"] == "en"


def test_push_notification_logs_sent_metrics_by_language(capsys):
    tokens = [
        SimpleNamespace(id="d1", token="ExponentPushToken[en1]", lang="en", registered_at=None),
        SimpleNamespace(id="d2", token="ExponentPushToken[en2]", lang="en", registered_at=None),
        SimpleNamespace(id="d3", token="ExponentPushToken[zh1]", lang="zh-CN", registered_at=None),
    ]

    class FakeIncident:
        type = "news"
        title = "Headline"
        abstract = "Summary"
        title_translate = {"zh-CN": "标题"}
        abstract_translate = {"zh-CN": "摘要"}
        incident_location = "CA"
        created_on = None

        def to_dict(self):
            return {"id": "inc-777"}

    with mock.patch("social_media_publishers.notification.Token.collection") as coll, mock.patch(
        "social_media_publishers.notification.PushClient"
    ) as client_cls:
        pn = PushNotification()
        pn.push_client = client_cls.return_value
        pn.push_client.publish_multiple.side_effect = lambda msgs: [
            PushTicket(push_message=m, status="ok", message="", details=None, id="t") for m in msgs
        ]
        coll.fetch.return_value = tokens
        pn.publish(FakeIncident())

    lines = [l for l in capsys.readouterr().out.splitlines() if l.startswith("{")]
    parsed = [json.loads(l) for l in lines]
    assert parsed == [
        {
            "severity": "INFO",
            "event": "notification_sent",
            "incident_id": "inc-777",
            "lang": "en",
            "sent_count": 2,
        },
        {
            "severity": "INFO",
            "event": "notification_sent",
            "incident_id": "inc-777",
            "lang": "zh-CN",
            "sent_count": 1,
        },
    ]
