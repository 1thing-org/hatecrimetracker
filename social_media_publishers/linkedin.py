import json
import re
from datetime import datetime

import requests

from firestore.incidents import Incident
from social_media_publishers.publisher import (
    SITE_URL,
    SOCIAL_PUBLISH_SINCE,
    Publisher,
    incident_title,
    incident_url,
    truncate,
)

# Posts to the 1 Thing company page with the LinkedIn Posts API:
# https://learn.microsoft.com/linkedin/marketing/community-management/shares/posts-api
#
# Secret 1thing_linkedin_credential holds:
# {"client_id": "...", "client_secret": "...", "access_token": "...",
#  "refresh_token": "...", "redirect_uri": "...", "company_id": "..."}
#
# Access tokens last 60 days. When one expires, the publisher uses the
# refresh token to get a new one and saves it as a new secret version
# (the App Engine service account needs roles/secretmanager.secretVersionAdder
# on the secret for that). When the refresh token itself expires (365 days),
# someone has to authorize the app again; see refresh_linkedin_token.sh.
SECRET_NAME = "projects/46658644173/secrets/1thing_linkedin_credential"
API_URL = "https://api.linkedin.com/rest/posts"
TOKEN_URL = "https://www.linkedin.com/oauth/v2/accessToken"
# LinkedIn supports each API version for about a year; bump when it's retired.
# 202611 is supported through November 2027.
LINKEDIN_VERSION = "202611"
AUTHOR = "urn:li:organization:78324103"
HASHTAGS = ("StopAsianHate", "StopAAPIHate")
MAX_ABSTRACT_CHARS = 1000

# Characters that are markup in LinkedIn's "little text" format.
_LITTLE_TEXT_RESERVED = re.compile(r"([\\|{}@\[\]()<>#*_~])")


def escape_little_text(text: str) -> str:
    return _LITTLE_TEXT_RESERVED.sub(r"\\\1", text or "")


def post_commentary(incident) -> str:
    location = incident.incident_location or ""
    date = incident.incident_time.strftime("%m/%d/%Y")
    lines = [
        f"{location} - {date}: {incident_title(incident)}" if location else f"{date}: {incident_title(incident)}",
        truncate(incident.abstract, MAX_ABSTRACT_CHARS),
    ]
    if incident.url:
        lines.append(f"Source: {incident.url}")
    text = "\n".join(escape_little_text(line) for line in lines if line)
    tags = " ".join("{hashtag|\\#|%s}" % tag for tag in HASHTAGS)
    return f"{text}\n{tags}"


def post_body(incident) -> dict:
    return {
        "author": AUTHOR,
        "commentary": post_commentary(incident),
        "visibility": "PUBLIC",
        "distribution": {
            "feedDistribution": "MAIN_FEED",
            "targetEntities": [],
            "thirdPartyDistributionChannels": [],
        },
        "content": {
            "article": {
                "source": incident_url(incident),
                "title": "Anti-Asian Hate Crime Tracker",
                "description": "Check more anti-Asian hate incidents at the Hate Crime Tracker.",
            }
        },
        "lifecycleState": "PUBLISHED",
        "isReshareDisabledByAuthor": False,
    }


class LinkedIn(Publisher):
    published_since = SOCIAL_PUBLISH_SINCE

    def __init__(self, client=None):
        if client is None:
            from google.cloud import secretmanager

            client = secretmanager.SecretManagerServiceClient()
        self._client = client
        response = client.access_secret_version(request={"name": f"{SECRET_NAME}/versions/latest"})
        self._creds = json.loads(response.payload.data.decode("UTF-8"))
        if not self._creds.get("access_token"):
            raise RuntimeError("LinkedIn credential has no access_token")
        self._auth_broken = False

    def _headers(self):
        return {
            "Authorization": f"Bearer {self._creds['access_token']}",
            "LinkedIn-Version": LINKEDIN_VERSION,
            "X-Restli-Protocol-Version": "2.0.0",
        }

    def _post(self, body):
        try:
            return requests.post(API_URL, headers=self._headers(), json=body, timeout=20)
        except requests.RequestException as e:
            print("LinkedIn: request failed:", e)
            return None

    def _refresh_access_token(self) -> bool:
        refresh_token = self._creds.get("refresh_token")
        if not refresh_token:
            print("LinkedIn: access token expired and there is no refresh token")
            return False
        try:
            response = requests.post(TOKEN_URL, data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": self._creds["client_id"],
                "client_secret": self._creds["client_secret"],
            }, timeout=20)
        except requests.RequestException as e:
            print("LinkedIn: token refresh failed:", e)
            return False
        if not response.ok:
            # Don't log the body verbatim; only the error code.
            print("LinkedIn: token refresh rejected:", response.status_code, response.json().get("error"))
            return False
        tokens = response.json()
        self._creds["access_token"] = tokens["access_token"]
        if tokens.get("refresh_token"):
            self._creds["refresh_token"] = tokens["refresh_token"]
        try:
            self._client.add_secret_version(request={
                "parent": SECRET_NAME,
                "payload": {"data": json.dumps(self._creds).encode("UTF-8")},
            })
        except Exception as e:
            print("LinkedIn: refreshed the token but could not save it:", e)
        return True

    def publish(self, incident: Incident) -> datetime:
        if self._auth_broken:
            return None
        print("LinkedIn: publishing incident", incident.id)
        body = post_body(incident)
        response = self._post(body)
        if response is not None and response.status_code == 401:
            if self._refresh_access_token():
                response = self._post(body)
            else:
                self._auth_broken = True
        if response is None or response.status_code != 201:
            status = getattr(response, "status_code", None)
            text = getattr(response, "text", "")[:300]
            print("LinkedIn: failed to publish incident:", status, text)
            return None
        print("LinkedIn: posted", response.headers.get("x-restli-id"))
        return datetime.utcnow()
