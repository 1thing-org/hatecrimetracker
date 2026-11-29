from datetime import datetime, timezone
from social_media_publishers.publisher import Publisher
from firestore.incidents import Incident
from firestore.tokens import Token, delete_token

from exponent_server_sdk import (
    DeviceNotRegisteredError,
    PushClient,
    PushMessage,
    PushServerError,
    PushTicketError,
)

# Keep notification bodies short; iOS truncates around this length anyway.
MAX_BODY_CHARS = 178


def _notification_title(incident) -> str:
    if incident.title:
        return incident.title
    location = incident.incident_location or ""
    if incident.type == "self_report":
        return f"New user-reported incident{' in ' + location if location else ''}"
    return f"New incident{' in ' + location if location else ''}"


def _notification_body(incident) -> str:
    body = (incident.abstract or "").strip()
    if len(body) > MAX_BODY_CHARS:
        body = body[: MAX_BODY_CHARS - 1].rstrip() + "…"
    return body


def _as_naive_utc(value):
    """Firestore returns tz-aware datetimes; older code stored naive UTC.
    Normalize so the two can be compared."""
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


# Expo rejects batches that mix tokens from different Expo projects
# (experience IDs) with this error code. The error payload includes a
# `details` map of {experience_id: [tokens]} we can use to split the
# batch and retry one experience at a time.
EXPO_MIXED_EXPERIENCE_ERROR = "PUSH_TOO_MANY_EXPERIENCE_IDS"


class PushNotification(Publisher):
    def __init__(self) -> None:
        self.push_client = PushClient()

    def publish(self, incident: Incident) -> datetime:
        """Send the incident to every eligible device. Returns the publish
        time, or None if nothing could be delivered to Expo (so the cron
        retries later)."""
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

        incident_id = incident.to_dict().get("id")
        push_messages = [
            PushMessage(
                to=token_str,
                title=_notification_title(incident),
                body=_notification_body(incident),
                data={"incident_id": incident_id, "type": incident.type or "news"},
            )
            for token_str in token_index
        ]
        print(f"Sending {len(push_messages)} push notifications for incident {incident_id} ...")
        tickets = []
        self._send_with_experience_split(push_messages, token_index, tickets)
        if not tickets:
            print("Push failed: Expo accepted no messages.")
            return None
        ok, errors = self._handle_tickets(tickets, token_index)
        print(f"Push tickets: ok={ok} errors={errors}")
        return datetime.now()

    @staticmethod
    def _notify_cutoff(incident):
        # Self-reports become visible when approved, so devices that
        # registered between submission and approval should hear about it.
        approved_on = _as_naive_utc(getattr(incident, "approved_on", None))
        if incident.type == "self_report" and approved_on:
            return approved_on
        return _as_naive_utc(incident.created_on)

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
