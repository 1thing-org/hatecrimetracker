"""Contact Us form: forwards messages from the app to the Mailchimp audience.

The Mailchimp API key lives on the server (env var MAILCHIMP_API_KEY for
local runs, Secret Manager secret ``mailchimp_api_key`` in App Engine) so it
is never shipped inside the mobile app.
"""
import os
import re
from functools import lru_cache

import requests

MAILCHIMP_AUDIENCE_ID = "7735358229"
SECRET_ID = "mailchimp_api_key"

MAX_NAME = 100
MAX_EMAIL = 254
MAX_MESSAGE = 5000
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")


class InvalidContact(ValueError):
    pass


class ContactUnavailable(RuntimeError):
    pass


@lru_cache(maxsize=1)
def _api_key():
    key = os.environ.get("MAILCHIMP_API_KEY")
    if key:
        return key
    project = os.environ.get("GOOGLE_CLOUD_PROJECT")
    if not project:
        raise ContactUnavailable("Mailchimp API key is not configured")
    from google.cloud import secretmanager

    client = secretmanager.SecretManagerServiceClient()
    name = f"projects/{project}/secrets/{SECRET_ID}/versions/latest"
    try:
        resp = client.access_secret_version(request={"name": name})
    except Exception as e:
        raise ContactUnavailable(f"Cannot read secret {SECRET_ID}: {e}") from e
    return resp.payload.data.decode("utf-8").strip()


def _list_url(key):
    # Mailchimp keys end in their data center, e.g. "...-us21".
    _, sep, dc = key.rpartition("-")
    if not sep or not re.fullmatch(r"[a-z]+\d+", dc):
        raise ContactUnavailable("Mailchimp API key has no data center suffix")
    return f"https://{dc}.api.mailchimp.com/3.0/lists/{MAILCHIMP_AUDIENCE_ID}"


def _clean(value, field, max_len):
    value = (value or "").strip() if isinstance(value, str) else ""
    if not value:
        raise InvalidContact(f"{field} is required")
    if len(value) > max_len:
        raise InvalidContact(f"{field} is too long")
    return value


def validate(data):
    name = _clean(data.get("name"), "name", MAX_NAME)
    email = _clean(data.get("email"), "email", MAX_EMAIL)
    message = _clean(data.get("message"), "message", MAX_MESSAGE)
    if not _EMAIL_RE.match(email):
        raise InvalidContact("email is invalid")
    return name, email, message


def submit(data):
    name, email, message = validate(data)
    payload = {
        "members": [
            {
                "email_address": email,
                "status": "subscribed",
                "merge_fields": {"NAME": name, "MESSAGE": message},
            }
        ],
        # Without this a second message from the same person is dropped.
        "update_existing": True,
    }
    resp = requests.post(_list_url(_api_key()), json=payload, auth=("onething", _api_key()), timeout=10)
    if not resp.ok:
        raise RuntimeError(f"Mailchimp returned {resp.status_code}: {resp.text[:300]}")
    body = resp.json()
    if body.get("error_count"):
        raise RuntimeError(f"Mailchimp rejected the contact: {body.get('errors')}")
