import json
from datetime import datetime, timezone
from social_media_publishers.publisher import (
    NOTIFICATION_PUBLISH_SINCE,
    Publisher,
    as_naive_utc,
    incident_title,
    publish_reference_time,
    truncate,
)
from firestore.incidents import Incident
from firestore.tokens import Token, delete_token
import translate as translate_mod

from exponent_server_sdk import (
    DeviceNotRegisteredError,
    PushClient,
    PushMessage,
    PushServerError,
    PushTicketError,
)

# Keep notification bodies short; iOS truncates around this length anyway.
MAX_BODY_CHARS = 178

# Localized fallback titles for self-reported incidents without an explicit title.
_SELF_REPORT_TITLE_TEMPLATES = {
    "en": "New user-reported incident in {loc}",
    "zh-CN": "{loc} 有新的用户上报事件",
    "zh-TW": "{loc} 有新的用戶回報事件",
    "ja": "{loc}で新しいユーザー報告の事件がありました",
    "ko": "{loc}에서 새로운 사용자 제보 사건이 접수되었습니다",
    "vi": "Sự cố mới do người dùng báo cáo tại {loc}",
    "fil": "Bagong insidenteng iniulat ng user sa {loc}",
    "th": "มีรายงานเหตุการณ์ใหม่จากผู้ใช้ใน {loc}",
    "hi": "{loc} में उपयोगकर्ता द्वारा रिपोर्ट की गई नई घटना",
    "bn": "{loc}-এ ব্যবহারকারীর রিপোর্ট করা নতুন ঘটনা",
    "km": "ករណីថ្មីដែលរាយការណ៍ដោយអ្នកប្រើនៅ {loc}",
    "mn": "{loc} дахь хэрэглэгчийн мэдээлсэн шинэ тохиолдол",
    "my-MM": "{loc} တွင် အသုံးပြုသူတိုင်ကြားသော ဖြစ်စဉ်အသစ်",
    "si": "{loc} හි පරිශීලකයෙකු වාර්තා කළ නව සිදුවීමක්",
}

_SELF_REPORT_TITLE_NO_LOC = {
    "en": "New user-reported incident",
    "zh-CN": "有新的用户上报事件",
    "zh-TW": "有新的用戶回報事件",
    "ja": "新しいユーザー報告の事件",
    "ko": "새로운 사용자 제보 사건",
    "vi": "Sự cố mới do người dùng báo cáo",
    "fil": "Bagong insidenteng iniulat ng user",
    "th": "มีรายงานเหตุการณ์ใหม่จากผู้ใช้",
    "hi": "उपयोगकर्ता द्वारा रिपोर्ट की गई नई घटना",
    "bn": "ব্যবহারকারীর রিপোর্ট করা নতুন ঘটনা",
    "km": "ករណីថ្មីដែលរាយការណ៍ដោយអ្នកប្រើ",
    "mn": "Хэрэглэгчийн мэдээлсэн шинэ тохиолдол",
    "my-MM": "အသုံးပြုသူတိုင်ကြားသော ဖြစ်စဉ်အသစ်",
    "si": "පරිශීලකයෙකු වාර්තා කළ නව සිදුවීමක්",
}


def _translated_field(incident, field_name: str, lang: str):
    if not lang or lang == "en":
        return None
    mapping = getattr(incident, field_name, None)
    if isinstance(mapping, dict):
        val = mapping.get(lang)
        if val:
            return str(val).strip()
    return None


def _notification_title(incident, lang: str = "en") -> str:
    norm_lang = translate_mod.normalize_lang(lang)
    translated = _translated_field(incident, "title_translate", norm_lang)
    if translated:
        return translated
    raw_title = (getattr(incident, "title", None) or "").strip()
    if raw_title:
        return raw_title
    if getattr(incident, "type", None) == "self_report" and norm_lang != "en":
        loc = getattr(incident, "incident_location", None)
        if loc and norm_lang in _SELF_REPORT_TITLE_TEMPLATES:
            return _SELF_REPORT_TITLE_TEMPLATES[norm_lang].format(loc=loc)
        if not loc and norm_lang in _SELF_REPORT_TITLE_NO_LOC:
            return _SELF_REPORT_TITLE_NO_LOC[norm_lang]
    return incident_title(incident)


def _notification_body(incident, lang: str = "en") -> str:
    norm_lang = translate_mod.normalize_lang(lang)
    translated = _translated_field(incident, "abstract_translate", norm_lang)
    text = translated if translated else getattr(incident, "abstract", "")
    return truncate(text, MAX_BODY_CHARS)


def _ensure_incident_translations(incident, langs):
    """Best-effort on-the-fly translation for any requested push language not
    already present on `incident`. Never raises so push delivery is never
    blocked by a transient Cloud Translate error.
    """
    needed = []
    for raw_lang in langs:
        lang = translate_mod.normalize_lang(raw_lang)
        if lang == "en":
            continue
        has_title = bool(getattr(incident, "title", None))
        has_abstract = bool(getattr(incident, "abstract", None))
        title_ok = (not has_title) or bool(_translated_field(incident, "title_translate", lang))
        abstract_ok = (not has_abstract) or bool(_translated_field(incident, "abstract_translate", lang))
        if not (title_ok and abstract_ok):
            needed.append(lang)

    if not needed:
        return

    inc_dict = {
        "title": getattr(incident, "title", None),
        "abstract": getattr(incident, "abstract", None),
        "title_translate": dict(getattr(incident, "title_translate", None) or {}),
        "abstract_translate": dict(getattr(incident, "abstract_translate", None) or {}),
    }
    for lang in needed:
        try:
            translate_mod.translate_batch([inc_dict], lang)
        except Exception as e:
            print(f"Push notification translation to {lang} failed (falling back to English): {e}")

    if inc_dict["title_translate"]:
        incident.title_translate = inc_dict["title_translate"]
    if inc_dict["abstract_translate"]:
        incident.abstract_translate = inc_dict["abstract_translate"]


_as_naive_utc = as_naive_utc


# Expo rejects batches that mix tokens from different Expo projects
# (experience IDs) with this error code. The error payload includes a
# `details` map of {experience_id: [tokens]} we can use to split the
# batch and retry one experience at a time.
EXPO_MIXED_EXPERIENCE_ERROR = "PUSH_TOO_MANY_EXPERIENCE_IDS"


class PushNotification(Publisher):
    published_since = NOTIFICATION_PUBLISH_SINCE

    def __init__(self) -> None:
        self.push_client = PushClient()

    def publish(self, incident: Incident) -> datetime:
        """Send the incident to every eligible device in its preferred language
        (falling back to English). Returns the publish time, or None if nothing
        could be delivered to Expo (so the cron retries later)."""
        cutoff = self._notify_cutoff(incident)
        token_index = {}
        for token in Token.collection.fetch():
            if not token.token or not str(token.token).startswith(("ExponentPushToken[", "ExpoPushToken[")):
                continue
            registered_at = _as_naive_utc(getattr(token, "registered_at", None))
            # Only notify devices registered before the incident was added
            # (or, for self-reports, approved), so new installs aren't
            # flooded with older incidents. Tokens saved before
            # `registered_at` existed have no value; treat them as eligible.
            if registered_at is not None and cutoff is not None and registered_at > cutoff:
                continue
            token_index[token.token] = token

        if not token_index:
            print("No eligible devices to notify.")
            return datetime.now()

        requested_langs = {
            translate_mod.normalize_lang(getattr(tok_doc, "lang", None))
            for tok_doc in token_index.values()
        }
        _ensure_incident_translations(incident, requested_langs)

        incident_id = incident.to_dict().get("id")
        push_messages = []
        for token_str, tok_doc in token_index.items():
            device_lang = translate_mod.normalize_lang(getattr(tok_doc, "lang", None))
            push_messages.append(
                PushMessage(
                    to=token_str,
                    title=_notification_title(incident, device_lang),
                    body=_notification_body(incident, device_lang),
                    data={"incident_id": incident_id, "type": incident.type or "news"},
                )
            )
        print(f"Sending {len(push_messages)} push notifications for incident {incident_id} ...")
        tickets = []
        self._send_with_experience_split(push_messages, token_index, tickets)
        if not tickets:
            print("Push failed: Expo accepted no messages.")
            return None
        ok, errors = self._handle_tickets(tickets, token_index)
        print(f"Push tickets: ok={ok} errors={errors}")
        self._log_sent_metrics(incident_id, tickets, token_index)
        return datetime.now()

    @staticmethod
    def _log_sent_metrics(incident_id, tickets, token_index):
        """Emit structured JSON logs to stdout so Cloud Logging / Cloud Monitoring
        can track notification delivery counts by language."""
        sent_by_lang = {}
        for ticket in tickets:
            try:
                ticket.validate_response()
            except Exception:
                continue
            tok_doc = token_index.get(ticket.push_message.to)
            lang = translate_mod.normalize_lang(getattr(tok_doc, "lang", None))
            sent_by_lang[lang] = sent_by_lang.get(lang, 0) + 1
        for lang, count in sorted(sent_by_lang.items()):
            print(
                json.dumps(
                    {
                        "severity": "INFO",
                        "event": "notification_sent",
                        "incident_id": incident_id,
                        "lang": lang,
                        "sent_count": count,
                    },
                    separators=(",", ":"),
                ),
                flush=True,
            )

    @staticmethod
    def _notify_cutoff(incident):
        # Self-reports become visible when approved, so devices that
        # registered between submission and approval should hear about it.
        return publish_reference_time(incident)

    @staticmethod
    def _handle_tickets(tickets, token_index):
        """Count ticket outcomes and drop tokens Expo reports as no longer
        registered (app uninstalled, notifications revoked, ...)."""
        ok = 0
        errors = 0
        for ticket in tickets:
            try:
                ticket.validate_response()
                ok += 1
            except DeviceNotRegisteredError:
                errors += 1
                token_str = ticket.push_message.to
                tok_doc = token_index.get(token_str)
                print(f"  device not registered; deleting token doc {getattr(tok_doc, 'id', None)}")
                if tok_doc is not None:
                    delete_token(tok_doc.id)
            except PushTicketError as e:
                errors += 1
                print(f"  push ticket error: {e.message} {e.push_response.details}")
        return ok, errors

    def _send_with_experience_split(self, push_messages, token_index, results_out):
        """Send `push_messages` with `publish_multiple`; if Expo rejects
        the request because it contains multiple experience IDs, split
        by experience and retry each group.
        """
        try:
            results_out.extend(self.push_client.publish_multiple(push_messages))
        except DeviceNotRegisteredError:
            # The SDK only raises this when receipts come back per-token;
            # for a mixed batch it bubbles up as PushServerError. We keep
            # this here for the per-experience retry path below.
            print("Token Not Registered in batch (unspecified).")
        except PushServerError as error:
            mixed = self._extract_experience_buckets(error)
            if mixed is None:
                print("Push failed: ", error.__dict__)
                return

            print(
                f"Expo rejected mixed-experience batch; splitting into "
                f"{len(mixed)} groups and retrying."
            )
            for experience_id, token_strs in mixed.items():
                sub_messages = [
                    pm for pm in push_messages if pm.to in set(token_strs)
                ]
                if not sub_messages:
                    continue
                print(
                    f"  -> retrying {len(sub_messages)} messages for "
                    f"experience {experience_id}"
                )
                try:
                    results_out.extend(
                        self.push_client.publish_multiple(sub_messages)
                    )
                except PushServerError as sub_error:
                    # If a per-experience send still fails, the tokens for
                    # that experience are unusable from this server (e.g.
                    # we have no push credentials for that project). Drop
                    # them so they stop poisoning future batches.
                    print(
                        f"     experience {experience_id} still failed: "
                        f"{sub_error.__dict__}. Deleting its tokens."
                    )
                    for tok_str in token_strs:
                        tok_doc = token_index.get(tok_str)
                        if tok_doc is not None:
                            delete_token(tok_doc.id)
                except DeviceNotRegisteredError:
                    print(
                        f"     experience {experience_id} reported "
                        f"DeviceNotRegistered; deleting affected tokens."
                    )
                    for tok_str in token_strs:
                        tok_doc = token_index.get(tok_str)
                        if tok_doc is not None:
                            delete_token(tok_doc.id)
                except ValueError:
                    print(
                        f"     experience {experience_id} had an invalid "
                        f"token; deleting its tokens."
                    )
                    for tok_str in token_strs:
                        tok_doc = token_index.get(tok_str)
                        if tok_doc is not None:
                            delete_token(tok_doc.id)
        except ValueError:
            # Whole batch had at least one malformed token; can't tell
            # which one from here, so just log and move on. The
            # per-experience path above handles the targeted case.
            print("Invalid push token in batch.")

    @staticmethod
    def _extract_experience_buckets(error):
        """If `error` is the Expo PUSH_TOO_MANY_EXPERIENCE_IDS error,
        return the {experience_id: [tokens]} map from its details.
        Otherwise return None.
        """
        response_data = getattr(error, "response_data", None) or {}
        errors = response_data.get("errors") or []
        for err in errors:
            if err.get("code") == EXPO_MIXED_EXPERIENCE_ERROR:
                details = err.get("details") or {}
                if isinstance(details, dict) and details:
                    return details
        return None
