from datetime import datetime
from social_media_publishers.linkedin import LinkedIn
from social_media_publishers.twitter_v2 import TwitterV2
from social_media_publishers.notification import PushNotification
from firestore.incidents import Incident

# Incidents are published (push notification, and optionally social media)
# in two ways:
#   - right away, when an incident is created or a self-report is approved
#     (publish_incident_by_id, called from POST /incidents), and
#   - by the /publish_incidents cron, which catches anything the immediate
#     path missed (e.g. a transient Expo outage).
# Both use publish_incident, and publish_status records which targets are
# done, so an incident is only sent once per target.


def _publishers():
    return {
        # "twitter": TwitterV2(),
        # "linkedin": LinkedIn(),
        "notification": PushNotification(),
    }


def is_publishable(incident) -> bool:
    # Never publish self-reported incidents that haven't been approved
    # by an admin. Unreviewed (or rejected) submissions must not reach
    # subscribers' devices. News incidents have no review gate.
    if incident.type == "self_report" and incident.self_report_status != "approved":
        return False
    return True


def publish_incident(incident, publishers=None):
    """Publish one incident to every target it hasn't been published to.
    Returns (success_count, failed_count). Does nothing for incidents that
    aren't publishable, so a report still pending review is picked up once
    an admin approves it.
    """
    if not is_publishable(incident):
        print(
            "Skipping self-report incident {} with status '{}' (not approved)".format(
                incident.to_dict().get("id"), incident.self_report_status
            )
        )
        return 0, 0

    publishers = publishers if publishers is not None else _publishers()
    success = 0
    failed = 0
    for target, publisher in publishers.items():
        if not incident.publish_status:
            incident.publish_status = {}
        if incident.publish_status.get(target):
            continue  # already published to the target
        print("Publishing incident to {} using publisher {}".format(target, publisher))
        publish_time = publisher.publish(incident)
        if not publish_time:
            print("Failed to publish to ", target)
            failed += 1
            continue
        print("Successfully published to ", target, " at ", publish_time)
        incident.publish_status[target] = publish_time
        try:
            incident.save()
            print("Successfully saved publish_status: " + incident.to_dict()["id"])
        except Exception as e:
            print("An error occurred:", e, incident.to_dict()["id"])
        success += 1
    return success, failed


def publish_incident_by_id(incident_id):
    """Publish a single incident right after it was created or approved."""
    incident = Incident.collection.get(f"incident/{incident_id}")
    if not incident:
        print(f"publish_incident_by_id: incident {incident_id} not found")
        return 0, 0
    return publish_incident(incident)


# check all incidents in database, and publish those have not yet been published yet
# update incident.publish_status when done
def publish_incidents():
    success = 0
    failed = 0
    publishers = _publishers()
    incidents = (
        Incident.collection.filter("incident_time", ">=", datetime(2024, 1, 1))
        .order("incident_time")
        .fetch()
    )
    for incident in incidents:
        s, f = publish_incident(incident, publishers)
        success += s
        failed += f
    print("success:", success, " failed:", failed)
    return {"success": success, "failed": failed}
