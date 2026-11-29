from datetime import datetime
from unittest import mock

from firestore import incidents
from firestore.incidents import Incident


def existing_report(status, approved_on=None):
    inc = Incident()
    inc.type = "self_report"
    inc.self_report_status = status
    inc.approved_on = approved_on
    return inc


def run_upsert(existing, new_status):
    data = {"id": "abc", "type": "self_report", "incident_time": "2026-11-28",
            "incident_location": "CA", "abstract": "x", "self_report_status": new_status}
    with mock.patch.object(Incident, "collection") as coll, \
         mock.patch.object(Incident, "upsert", return_value=mock.Mock(id="abc")):
        coll.get.return_value = existing
        incidents.upsert_incident(data, to_flush_cache=False)
    return existing


def test_approved_on_is_set_when_report_becomes_approved():
    inc = run_upsert(existing_report("new"), "approved")
    assert isinstance(inc.approved_on, datetime)


def test_approved_on_is_kept_on_later_edits():
    first = datetime(2026, 1, 1)
    inc = run_upsert(existing_report("approved", approved_on=first), "approved")
    assert inc.approved_on == first


def test_rejecting_does_not_set_approved_on():
    inc = run_upsert(existing_report("new"), "rejected")
    assert inc.approved_on is None
