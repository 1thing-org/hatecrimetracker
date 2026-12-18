import json
from datetime import datetime

import requests
from requests_oauthlib import OAuth1Session

from firestore.incidents import Incident
from social_media_publishers.publisher import (
    SITE_URL,
    SOCIAL_PUBLISH_SINCE,
    Publisher,
    incident_title,
    incident_url,
    truncate,
)

# Posts to https://x.com/1Thing_Org through the X API v2.
# Sample code: https://github.com/twitterdev/Twitter-API-v2-sample-code/blob/main/Manage-Tweets/create_tweet.py
#
# Secret 1thing_twitter_credential holds:
# {"api_key": "...", "api_key_secret": "...", "access_token": "...",
#  "access_token_secret": "...", ...}
SECRET_VERSION = "projects/46658644173/secrets/1thing_twitter_credential/versions/latest"
API_URL = "https://api.twitter.com/2/tweets"

MAX_TWEET_CHARS = 280
# X counts every link as 23 characters, whatever its real length.
TCO_URL_CHARS = 23
HASHTAG = "#1thingagainstracism"


def tweet_text(incident) -> str:
    location = incident.incident_location or ""
    date = incident.incident_time.strftime("%m/%d/%Y")
    head = f"{location} - {date}: " if location else f"{date}: "
    link = incident_url(incident)
    tail = f"\n{link} {HASHTAG}"
    tail_chars = len(tail) - len(link) + TCO_URL_CHARS
    title = truncate(incident_title(incident), MAX_TWEET_CHARS - len(head) - tail_chars)
    return head + title + tail


class TwitterV2(Publisher):
    published_since = SOCIAL_PUBLISH_SINCE

    def __init__(self, credential=None):
        if credential is None:
            from google.cloud import secretmanager

            client = secretmanager.SecretManagerServiceClient()
            response = client.access_secret_version(request={"name": SECRET_VERSION})
            credential = json.loads(response.payload.data.decode("UTF-8"))
        self._oauth = OAuth1Session(
            credential["api_key"],
            client_secret=credential["api_key_secret"],
            resource_owner_key=credential["access_token"],
            resource_owner_secret=credential["access_token_secret"],
        )
        self._billing_blocked = False

    def publish(self, incident: Incident) -> datetime:
        if self._billing_blocked:
            return None
        print("Publish incident to twitter:", incident.id)
        try:
            response = self._oauth.post(API_URL, json={"text": tweet_text(incident)}, timeout=20)
        except requests.RequestException as e:
            print("Twitter: request failed:", e)
            return None
        if response.status_code != 201:
            print("Twitter: failed to post:", response.status_code, response.text[:300])
            if response.status_code == 402:
                self._billing_blocked = True
            return None
        print("Twitter: posted", response.json().get("data", {}).get("id"))
        return datetime.utcnow()
