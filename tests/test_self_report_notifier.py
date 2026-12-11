from unittest.mock import MagicMock

import main
import self_report_notifier


def test_notify_sends_via_smtp_to_default_recipient(monkeypatch):
    self_report_notifier._load_config.cache_clear()
    monkeypatch.setenv("SMTP_USER", "alerts@1thing.org")
    monkeypatch.setenv("SMTP_PASSWORD", "app-pass-1234")
    monkeypatch.delenv("RESEND_API_KEY", raising=False)
    monkeypatch.delenv("SELF_REPORT_NOTIFY_TO", raising=False)

    fake_server = MagicMock()
    smtp_ctx = MagicMock()
    smtp_ctx.__enter__.return_value = fake_server
    smtp_cls = MagicMock(return_value=smtp_ctx)
    monkeypatch.setattr(self_report_notifier.smtplib, "SMTP", smtp_cls)

    sent = self_report_notifier.notify_new_self_report(
        "sr-123",
        {
            "incident_location": "CA",
            "incident_time": "2026-12-10",
            "abstract": "Witnessed harassment <outside> station.",
            "attachments": ["https://example.com/a.jpg"],
        },
    )

    assert sent is True
    smtp_cls.assert_called_once_with("smtp.gmail.com", 587, timeout=10)
    fake_server.starttls.assert_called_once()
    fake_server.login.assert_called_once_with("alerts@1thing.org", "app-pass-1234")
    fake_server.send_message.assert_called_once()
    msg = fake_server.send_message.call_args[0][0]
    assert msg["To"] == "lima@1thing.org"
    assert msg["From"] == "alerts@1thing.org"
    assert "CA" in msg["Subject"]
    assert "sr-123" in msg.get_body(preferencelist=("plain",)).get_content()
    assert "&lt;outside&gt;" in msg.get_body(preferencelist=("html",)).get_content()
    self_report_notifier._load_config.cache_clear()


def test_notify_sends_via_resend_when_configured(monkeypatch):
    self_report_notifier._load_config.cache_clear()
    monkeypatch.setenv("RESEND_API_KEY", "re_test_key")
    monkeypatch.delenv("SMTP_USER", raising=False)
    monkeypatch.delenv("SMTP_PASSWORD", raising=False)

    fake_resp = MagicMock(ok=True, status_code=200)
    post_mock = MagicMock(return_value=fake_resp)
    monkeypatch.setattr(self_report_notifier.requests, "post", post_mock)

    sent = self_report_notifier.notify_new_self_report(
        "sr-456",
        {"incident_location": "NY", "incident_time": "2026-12-10", "abstract": "Test report"},
    )

    assert sent is True
    post_mock.assert_called_once()
    _, kwargs = post_mock.call_args
    assert kwargs["json"]["to"] == ["lima@1thing.org"]
    assert "sr-456" in kwargs["json"]["text"]
    self_report_notifier._load_config.cache_clear()


def test_post_new_self_report_triggers_email_and_does_not_fail_on_email_error(monkeypatch):
    monkeypatch.setattr(main, "_is_admin", lambda _req: False)
    monkeypatch.setattr(main.firestore.incidents, "upsert_incident", lambda incident_data: "sr-789")
    monkeypatch.setattr(main.incident_publisher, "publish_incident_by_id", lambda _id: None)

    notify_mock = MagicMock(side_effect=RuntimeError("SMTP down"))
    monkeypatch.setattr(main.self_report_notifier, "notify_new_self_report", notify_mock)

    client = main.app.test_client()
    resp = client.post(
        "/incidents",
        json={
            "type": "self_report",
            "incident_time": "2026-12-10",
            "incident_location": "CA",
            "abstract": "User submitted report",
        },
    )

    assert resp.status_code == 201
    notify_mock.assert_called_once()
    assert notify_mock.call_args[0][0] == "sr-789"


def test_post_self_report_update_does_not_trigger_new_report_email(monkeypatch):
    monkeypatch.setattr(main, "_check_is_admin", lambda _req: None)
    monkeypatch.setattr(main, "_is_admin", lambda _req: True)
    monkeypatch.setattr(main.firestore.incidents, "upsert_incident", lambda incident_data: "sr-789")
    monkeypatch.setattr(main.incident_publisher, "publish_incident_by_id", lambda _id: None)

    notify_mock = MagicMock()
    monkeypatch.setattr(main.self_report_notifier, "notify_new_self_report", notify_mock)

    client = main.app.test_client()
    resp = client.post(
        "/incidents",
        json={
            "id": "sr-789",
            "type": "self_report",
            "self_report_status": "approved",
            "incident_time": "2026-12-10",
            "incident_location": "CA",
            "abstract": "Admin approved report",
        },
    )

    assert resp.status_code == 201
    notify_mock.assert_not_called()
