import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

import pytest

import incident_publisher
from social_media_publishers import linkedin, twitter_v2
from social_media_publishers.publisher import SOCIAL_PUBLISH_SINCE

AFTER = SOCIAL_PUBLISH_SINCE + timedelta(days=1)
BEFORE = SOCIAL_PUBLISH_SINCE - timedelta(days=1)


class FakeIncident:
    def __init__(self, **kw):
        self.id = kw.pop("id", "inc-1")
        self.type = kw.pop("type", "news")
        self.self_report_status = kw.pop("self_report_status", "new")
        self.title = kw.pop("title", "Man attacked on subway")
        self.abstract = kw.pop("abstract", "Something happened.")
        self.incident_location = kw.pop("incident_location", "NY")
        self.incident_time = kw.pop("incident_time", datetime(2026, 12, 1))
        self.url = kw.pop("url", "https://news.example/story")
        self.created_on = kw.pop("created_on", AFTER)
        self.approved_on = kw.pop("approved_on", None)
        self.publish_status = kw.pop("publish_status", {})
        self.saved = 0
        assert not kw, kw

    def to_dict(self):
        return {"id": self.id}

    def save(self):
        self.saved += 1


def social_publisher():
    p = mock.Mock()
    p.published_since = SOCIAL_PUBLISH_SINCE
    p.publish.return_value = AFTER
    return p


# ---------------------------------------------------------------- backlog guard

def test_old_incidents_are_never_posted_to_social_media():
    social = social_publisher()
    push = mock.Mock()
    push.publish.return_value = AFTER
    incident = FakeIncident(created_on=BEFORE)
    assert incident_publisher.publish_incident(incident, {"twitter": social, "notification": push}) == (1, 0)
    social.publish.assert_not_called()
    assert "twitter" not in incident.publish_status  # left alone, not marked done
    push.publish.assert_called_once()


def test_new_incidents_are_posted():
    social = social_publisher()
    incident = FakeIncident(created_on=AFTER)
    assert incident_publisher.publish_incident(incident, {"twitter": social}) == (1, 0)
    assert incident.publish_status["twitter"] == AFTER


def test_self_report_uses_approval_time():
    social = social_publisher()
    incident = FakeIncident(type="self_report", self_report_status="approved",
                            created_on=BEFORE, approved_on=AFTER)
    assert incident_publisher.publish_incident(incident, {"linkedin": social}) == (1, 0)


def test_one_broken_publisher_does_not_stop_the_others():
    def broken():
        raise RuntimeError("expired credentials")

    with mock.patch.object(incident_publisher, "_PUBLISHER_FACTORIES",
                           (("notification", mock.Mock), ("linkedin", broken))):
        publishers = incident_publisher._publishers()
    assert list(publishers) == ["notification"]


# ---------------------------------------------------------------- twitter

TWITTER_CRED = {"api_key": "k", "api_key_secret": "s", "access_token": "t", "access_token_secret": "ts"}


def test_tweet_fits_in_280_characters():
    incident = FakeIncident(id="inc-42", title="x" * 400)
    expected_link = f"{twitter_v2.SITE_URL}/incidents/inc-42"
    text = twitter_v2.tweet_text(incident)
    counted = len(text) - len(expected_link) + twitter_v2.TCO_URL_CHARS
    assert counted == twitter_v2.MAX_TWEET_CHARS
    assert text.startswith("NY - 12/01/2026: xxx") and "…" in text
    assert text.endswith(f"{expected_link} #1thingagainstracism")


def test_tweet_falls_back_to_site_url_without_id():
    text = twitter_v2.tweet_text(FakeIncident(id=None))
    assert text.endswith(f"{twitter_v2.SITE_URL} #1thingagainstracism")


def test_tweet_for_untitled_self_report():
    text = twitter_v2.tweet_text(FakeIncident(type="self_report", title=None, incident_location="CA"))
    assert text.startswith("CA - 12/01/2026: New user-reported incident in CA\n")


@pytest.mark.parametrize("status, expected", [(201, True), (403, False)])
def test_twitter_publish_result(status, expected):
    pub = twitter_v2.TwitterV2(credential=TWITTER_CRED)
    resp = mock.Mock(status_code=status, text="err", json=lambda: {"data": {"id": "1"}})
    with mock.patch.object(pub._oauth, "post", return_value=resp) as post:
        result = pub.publish(FakeIncident())
    assert (result is not None) is expected
    assert post.call_args.kwargs["json"]["text"].startswith("NY - 12/01/2026")


# ---------------------------------------------------------------- linkedin

LINKEDIN_CRED = {"client_id": "cid", "client_secret": "csec", "access_token": "old",
                 "refresh_token": "refresh", "redirect_uri": "x", "company_id": "1"}


def secret_client(cred=LINKEDIN_CRED):
    client = mock.Mock()
    client.access_secret_version.return_value = SimpleNamespace(
        payload=SimpleNamespace(data=json.dumps(cred).encode()))
    return client


def response(status, body=None, headers=None):
    return mock.Mock(status_code=status, ok=200 <= status < 300, text=json.dumps(body or {}),
                     json=lambda: body or {}, headers=headers or {})


def test_commentary_escapes_markup_and_tags():
    text = linkedin.post_commentary(FakeIncident(title="Attack (video) #news", abstract="a_b"))
    assert text.startswith("NY - 12/01/2026: Attack \\(video\\) \\#news\n")
    assert "a\\_b" in text
    assert "Source: https://news.example/story" in text
    assert text.endswith("{hashtag|\\#|StopAsianHate} {hashtag|\\#|StopAAPIHate}")


def test_commentary_without_url_has_no_source_line():
    text = linkedin.post_commentary(FakeIncident(url=None))
    assert "Source" not in text


def test_linkedin_posts_as_the_organization():
    pub = linkedin.LinkedIn(client=secret_client())
    with mock.patch.object(linkedin.requests, "post",
                           return_value=response(201, headers={"x-restli-id": "urn:li:share:1"})) as post:
        assert pub.publish(FakeIncident(id="inc-99")) is not None
    kwargs = post.call_args.kwargs
    assert post.call_args.args[0] == linkedin.API_URL
    assert kwargs["json"]["author"] == linkedin.AUTHOR
    assert kwargs["json"]["content"]["article"]["source"] == f"{linkedin.SITE_URL}/incidents/inc-99"
    assert kwargs["headers"]["LinkedIn-Version"] == linkedin.LINKEDIN_VERSION
    assert kwargs["headers"]["Authorization"] == "Bearer old"


def test_linkedin_refreshes_expired_token_and_saves_it():
    client = secret_client()
    pub = linkedin.LinkedIn(client=client)
    calls = [response(401), response(200, {"access_token": "new", "refresh_token": "r2"}), response(201)]
    with mock.patch.object(linkedin.requests, "post", side_effect=calls) as post:
        assert pub.publish(FakeIncident()) is not None
    assert post.call_args_list[1].args[0] == linkedin.TOKEN_URL
    assert post.call_args_list[2].kwargs["headers"]["Authorization"] == "Bearer new"
    saved = json.loads(client.add_secret_version.call_args.kwargs["request"]["payload"]["data"])
    assert saved["access_token"] == "new" and saved["refresh_token"] == "r2"


def test_linkedin_gives_up_when_refresh_fails():
    pub = linkedin.LinkedIn(client=secret_client())
    calls = [response(401), response(400, {"error": "invalid_grant"})]
    with mock.patch.object(linkedin.requests, "post", side_effect=calls):
        assert pub.publish(FakeIncident()) is None


def test_linkedin_without_access_token_fails_to_start():
    with pytest.raises(RuntimeError):
        linkedin.LinkedIn(client=secret_client({"client_id": "c", "client_secret": "s"}))


# ---------------------------------------------------------------- pause switch

def test_disable_publishers_all_pauses_everything(monkeypatch):
    monkeypatch.setenv("DISABLE_PUBLISHERS", "all")
    factory = mock.Mock()
    with mock.patch.object(
        incident_publisher,
        "_PUBLISHER_FACTORIES",
        (("notification", factory), ("twitter", factory), ("linkedin", factory)),
    ):
        assert incident_publisher._publishers() == {}
        assert incident_publisher.publish_incident_by_id("inc-1") == (0, 0)
        assert incident_publisher.publish_incidents() == {"success": 0, "failed": 0}
    factory.assert_not_called()


def test_disable_publishers_single_target(monkeypatch):
    monkeypatch.setenv("DISABLE_PUBLISHERS", "notification")
    notif_factory = mock.Mock()
    tw_factory = mock.Mock(return_value="tw-inst")
    with mock.patch.object(
        incident_publisher,
        "_PUBLISHER_FACTORIES",
        (("notification", notif_factory), ("twitter", tw_factory)),
    ):
        publishers = incident_publisher._publishers()
    assert list(publishers) == ["twitter"]
    notif_factory.assert_not_called()
    tw_factory.assert_called_once()


def test_push_notification_skips_pre_cutoff_backlog():
    from social_media_publishers.notification import PushNotification
    from social_media_publishers.publisher import NOTIFICATION_PUBLISH_SINCE

    assert PushNotification.published_since == NOTIFICATION_PUBLISH_SINCE
    push = mock.Mock()
    push.published_since = PushNotification.published_since
    push.publish.return_value = NOTIFICATION_PUBLISH_SINCE + timedelta(minutes=5)

    imported_before = FakeIncident(created_on=NOTIFICATION_PUBLISH_SINCE - timedelta(minutes=1))
    assert incident_publisher.publish_incident(imported_before, {"notification": push}) == (0, 0)
    push.publish.assert_not_called()

    created_after = FakeIncident(created_on=NOTIFICATION_PUBLISH_SINCE + timedelta(minutes=1))
    assert incident_publisher.publish_incident(created_after, {"notification": push}) == (1, 0)
    push.publish.assert_called_once()


