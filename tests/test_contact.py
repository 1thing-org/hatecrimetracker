from unittest import mock

import pytest

import contact
import main


@pytest.fixture
def client():
    main.app.testing = True
    return main.app.test_client()


@pytest.fixture
def mailchimp(monkeypatch):
    contact._api_key.cache_clear()
    monkeypatch.setenv("MAILCHIMP_API_KEY", "test-key-us6")
    with mock.patch.object(contact.requests, "post") as post:
        post.return_value = mock.Mock(ok=True, status_code=200, json=lambda: {"error_count": 0})
        yield post
    contact._api_key.cache_clear()


VALID = {"name": "Ann", "email": "ann@example.test", "message": "Hello"}


def test_valid_message_is_forwarded_with_server_key(client, mailchimp):
    r = client.post("/contact", json=VALID)
    assert r.status_code == 200
    kwargs = mailchimp.call_args.kwargs
    assert mailchimp.call_args.args[0] == "https://us6.api.mailchimp.com/3.0/lists/7735358229"
    assert kwargs["auth"] == ("onething", "test-key-us6")
    member = kwargs["json"]["members"][0]
    assert member["email_address"] == "ann@example.test"
    assert member["merge_fields"] == {"NAME": "Ann", "MESSAGE": "Hello"}
    assert kwargs["json"]["update_existing"] is True


@pytest.mark.parametrize("override", [
    {"name": ""},
    {"email": "not-an-email"},
    {"message": "   "},
    {"message": "x" * (contact.MAX_MESSAGE + 1)},
    {"name": 123},
])
def test_invalid_input_is_rejected(client, mailchimp, override):
    r = client.post("/contact", json=dict(VALID, **override))
    assert r.status_code == 400
    mailchimp.assert_not_called()


def test_non_json_body_is_rejected(client, mailchimp):
    assert client.post("/contact", data="hi").status_code == 400


def test_mailchimp_failure_returns_502(client, mailchimp):
    mailchimp.return_value = mock.Mock(ok=False, status_code=401, text="bad key")
    assert client.post("/contact", json=VALID).status_code == 502


def test_mailchimp_member_error_returns_502(client, mailchimp):
    mailchimp.return_value = mock.Mock(ok=True, status_code=200,
                                       json=lambda: {"error_count": 1, "errors": [{"error": "x"}]})
    assert client.post("/contact", json=VALID).status_code == 502


def test_missing_key_returns_503(client, monkeypatch):
    contact._api_key.cache_clear()
    monkeypatch.delenv("MAILCHIMP_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    with mock.patch.object(contact.requests, "post") as post:
        assert client.post("/contact", json=VALID).status_code == 503
        post.assert_not_called()
    contact._api_key.cache_clear()


def test_key_without_data_center_returns_503(client, monkeypatch):
    contact._api_key.cache_clear()
    monkeypatch.setenv("MAILCHIMP_API_KEY", "nodatacenter")
    with mock.patch.object(contact.requests, "post") as post:
        assert client.post("/contact", json=VALID).status_code == 503
        post.assert_not_called()
    contact._api_key.cache_clear()
