from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

import pytest
from exponent_server_sdk import PushTicket

import main
import translate
from social_media_publishers import notification
from social_media_publishers.notification import PushNotification


NOW = datetime(2026, 12, 16, 12, 0, 0)


@pytest.mark.parametrize(
    "raw, expected",
    [
        (None, "en"),
        ("", "en"),
        ("en", "en"),
        ("en-US", "en"),
        ("en_US", "en"),
        ("zh-CN", "zh-CN"),
        ("zh_CN", "zh-CN"),
        ("zh-Hans-US", "zh-CN"),
        ("zh-HK", "zh-TW"),
        ("zh-Hant", "zh-TW"),
        ("zh_TW", "zh-TW"),
        ("ko-KR", "ko"),
        ("ja-JP", "ja"),
        ("vi-VN", "vi"),
        ("tl-PH", "fil"),
        ("my", "my-MM"),
    ],
)
def test_normalize_lang(raw, expected):
    assert translate.normalize_lang(raw) == expected


def test_translate_batch_handles_mixed_news_and_titleless_self_report(monkeypatch):
    def fake_translate_text(**kwargs):
        contents = kwargs["contents"]
        lang = kwargs["target_language_code"]
        return SimpleNamespace(
            translations=[SimpleNamespace(translated_text=f"[{lang}] {c}") for c in contents]
        )

    monkeypatch.setattr(
        translate,
        "translate_api_client",
        SimpleNamespace(translate_text=fake_translate_text),
    )

    batch = [
        {"id": "n1", "type": "news", "title": "Headline", "abstract": "News body"},
        {"id": "s1", "type": "self_report", "title": None, "abstract": "Report body"},
    ]
    result = translate.translate_batch(batch, "zh-CN")

    assert result[0]["title_translate"] == {"zh-CN": "[zh-CN] Headline"}
    assert result[0]["abstract_translate"] == {"zh-CN": "[zh-CN] News body"}
    assert "title_translate" not in result[1]
    assert result[1]["abstract_translate"] == {"zh-CN": "[zh-CN] Report body"}


def test_translate_incident_by_id_translates_and_saves_once(monkeypatch):
    inc = {"id": "inc-1", "type": "news", "title": "Hello", "abstract": "World"}
    monkeypatch.setattr(translate, "get_incident_by_id", lambda _id: (inc, 200))
    monkeypatch.setattr(
        translate,
        "translate_api_client",
        SimpleNamespace(
            translate_text=lambda **kw: SimpleNamespace(
                translations=[
                    SimpleNamespace(translated_text=f"[{kw['target_language_code']}] {c}")
                    for c in kw["contents"]
                ]
            )
        ),
    )
    saved = []
    monkeypatch.setattr(translate, "upsert_incident", lambda d: saved.append(d))

    updated = translate.translate_incident_by_id("inc-1", target_langs=("zh-CN", "ko"))
    assert updated is True
    assert len(saved) == 1
    assert saved[0]["title_translate"] == {"zh-CN": "[zh-CN] Hello", "ko": "[ko] Hello"}
    assert saved[0]["abstract_translate"] == {"zh-CN": "[zh-CN] World", "ko": "[ko] World"}


def test_upsert_endpoint_translates_before_publishing(monkeypatch):
    call_order = []
    monkeypatch.setattr(main, "_get_user", lambda _req: mock.Mock(email="admin@1thing.org"))
    monkeypatch.setattr(main.firestore.admins, "is_admin", lambda _email: True)
    monkeypatch.setattr(
        main.firestore.incidents,
        "upsert_incident",
        lambda incident_data: (call_order.append("upsert"), "inc-99")[1],
    )
    monkeypatch.setattr(
        main,
        "translate_incident_by_id",
        lambda iid: call_order.append(("translate", iid)),
    )
    monkeypatch.setattr(
        main.incident_publisher,
        "publish_incident_by_id",
        lambda iid: call_order.append(("publish", iid)),
    )

    client = main.app.test_client()
    resp = client.post(
        "/incidents",
        json={
            "type": "news",
            "title": "New incident",
            "abstract": "Details",
            "incident_time": "2026-12-16",
            "incident_location": "CA",
            "url": "https://example.com/news",
            "incident_source": "News",
            "created_by": "admin@1thing.org",
        },
    )
    assert resp.status_code == 201
    assert call_order == ["upsert", ("translate", "inc-99"), ("publish", "inc-99")]


def test_register_token_endpoint_passes_normalized_lang(monkeypatch):
    recorded = {}

    def fake_add_token(device_id, token, lang=None):
        recorded["args"] = (device_id, token, lang)
        return device_id

    monkeypatch.setattr(main, "add_token", fake_add_token)
    client = main.app.test_client()
    resp = client.put(
        "/token",
        json={"deviceId": "ios-123", "token": "ExponentPushToken[abc]", "lang": "zh_CN"},
    )
    assert resp.status_code == 200
    assert recorded["args"] == ("ios-123", "ExponentPushToken[abc]", "zh-CN")


def test_push_notification_sends_localized_messages_and_falls_back_to_english():
    class FakeIncident:
        id = "n1"
        type = "news"
        self_report_status = "approved"
        title = "Attack in SF"
        abstract = "An incident occurred in San Francisco."
        title_translate = {"zh-CN": "旧金山发生袭击事件"}
        abstract_translate = {"zh-CN": "旧金山发生了一起事件。"}
        incident_location = "CA"
        created_on = NOW
        approved_on = None

        def to_dict(self):
            return {"id": self.id}

    tokens = [
        SimpleNamespace(id="ios-en", token="ExponentPushToken[en]", registered_at=NOW - timedelta(hours=1), lang="en"),
        SimpleNamespace(id="ios-zh", token="ExponentPushToken[zh]", registered_at=NOW - timedelta(hours=1), lang="zh-CN"),
        SimpleNamespace(id="ios-ja", token="ExponentPushToken[ja]", registered_at=NOW - timedelta(hours=1), lang="ja"),
    ]

    with mock.patch.object(notification, "PushClient") as client_cls, \
         mock.patch.object(notification.Token, "collection") as coll, \
         mock.patch.object(notification, "delete_token"), \
         mock.patch.object(translate, "translate_batch", side_effect=RuntimeError("offline")):
        pn = PushNotification()
        pn.push_client = client_cls.return_value
        pn.push_client.publish_multiple.side_effect = lambda msgs: [
            PushTicket(push_message=m, status="ok", message="", details=None, id="t") for m in msgs
        ]
        coll.fetch.return_value = tokens
        result = pn.publish(FakeIncident())

    assert result is not None
    sent = {m.to: m for call in pn.push_client.publish_multiple.call_args_list for m in call.args[0]}
    assert sent["ExponentPushToken[en]"].title == "Attack in SF"
    assert sent["ExponentPushToken[en]"].body == "An incident occurred in San Francisco."
    assert sent["ExponentPushToken[zh]"].title == "旧金山发生袭击事件"
    assert sent["ExponentPushToken[zh]"].body == "旧金山发生了一起事件。"
    # Japanese translation failed -> gracefully falls back to English
    assert sent["ExponentPushToken[ja]"].title == "Attack in SF"
    assert sent["ExponentPushToken[ja]"].body == "An incident occurred in San Francisco."


def test_push_notification_localized_self_report_fallback_title():
    inc = SimpleNamespace(
        id="sr-1",
        type="self_report",
        title=None,
        title_translate={},
        abstract="Verbal harassment on subway.",
        abstract_translate={"zh-CN": "地铁上发生口头骚扰。"},
        incident_location="NY",
    )
    assert notification._notification_title(inc, "zh-CN") == "NY 有新的用户上报事件"
    assert notification._notification_body(inc, "zh-CN") == "地铁上发生口头骚扰。"
    assert notification._notification_title(inc, "en") == "New user-reported incident in NY"


def test_translate_incidents_splits_batches_by_char_budget(monkeypatch):
    batch_sizes = []

    def fake_translate_text(**kwargs):
        contents = kwargs["contents"]
        batch_sizes.append(sum(len(c) for c in contents))
        lang = kwargs["target_language_code"]
        return SimpleNamespace(
            translations=[SimpleNamespace(translated_text=f"[{lang}] {c[:10]}") for c in contents]
        )

    monkeypatch.setattr(
        translate,
        "translate_api_client",
        SimpleNamespace(translate_text=fake_translate_text),
    )
    monkeypatch.setattr(translate, "save_batch", lambda _b: None)
    monkeypatch.setattr(translate, "MAX_BATCH_CHARS", 1000)

    incidents = [
        {"id": f"i{idx}", "title": "T" * 100, "abstract": "A" * 500}
        for idx in range(4)
    ]
    translate.translate_incidents(incidents, "ja")

    # Each incident is 600 chars, so MAX_BATCH_CHARS=1000 splits into 4 single-item batches
    assert len(batch_sizes) == 4
    assert all(size <= 1000 for size in batch_sizes)
    assert all(inc["title_translate"]["ja"].startswith("[ja]") for inc in incidents)


def test_translate_incidents_survives_batch_error(monkeypatch):
    def failing_translate_text(**_kwargs):
        raise RuntimeError("400 Text is too long")

    monkeypatch.setattr(
        translate,
        "translate_api_client",
        SimpleNamespace(translate_text=failing_translate_text),
    )
    monkeypatch.setattr(translate, "save_batch", lambda _b: None)

    incidents = [{"id": "i1", "title": "Hello", "abstract": "World"}]
    result = translate.translate_incidents(incidents, "ko")
    assert result == incidents
    assert "title_translate" not in result[0]

