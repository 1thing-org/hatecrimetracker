from datetime import datetime, timezone
from unittest.mock import MagicMock

from firestore import incidents as inc_module


class _FakeDoc:
    def __init__(self, doc_id, data):
        self.id = doc_id
        self._data = data

    def to_dict(self):
        return dict(self._data)


def _setup_fake_firestore(monkeypatch, docs):
    """Patch firestore.Client so we can assert which query was executed."""
    recorded_wheres = []

    class _FakeQuery:
        def where(self, field, op, value):
            recorded_wheres.append((field, op, value))
            return self

        def stream(self):
            return iter(docs)

    fake_db = MagicMock()
    fake_db.collection.return_value = _FakeQuery()
    monkeypatch.setattr(inc_module.firestore, "Client", lambda: fake_db)
    inc_module.INCIDENT_CACHE.clear()
    return recorded_wheres


def test_self_report_query_uses_type_index_and_sorts_desc(monkeypatch):
    docs = [
        _FakeDoc("r1", {
            "type": "self_report",
            "self_report_status": "new",
            "incident_time": datetime(2026, 3, 1, tzinfo=timezone.utc),
            "incident_location": "CA",
        }),
        _FakeDoc("r2", {
            "type": "self_report",
            "self_report_status": "approved",
            "incident_time": datetime(2026, 5, 10),
            "incident_location": "NY",
        }),
        _FakeDoc("r3", {
            "type": "self_report",
            "self_report_status": "new",
            "incident_time": datetime(2025, 1, 1),
            "incident_location": "CA",
        }),
    ]
    recorded_wheres = _setup_fake_firestore(monkeypatch, docs)
    pagination_spy = MagicMock()
    monkeypatch.setattr(inc_module, "_get_pagination_info", pagination_spy)

    res = inc_module.queryIncidents(
        start=datetime(2026, 1, 1),
        end=datetime(2026, 12, 31),
        state="",
        type="self_report",
        self_report_status="all",
        page_size=100,
    )

    assert recorded_wheres == [("type", "==", "self_report")]
    pagination_spy.assert_not_called()
    assert [i["id"] for i in res["incidents"]] == ["r2", "r1"]
    assert res["pagination"]["has_next"] is False
    assert res["pagination"]["has_prev"] is False
    assert res["pagination"]["count"] == 2


def test_self_report_query_filters_status_state_and_page_size(monkeypatch):
    docs = [
        _FakeDoc("r1", {
            "type": "self_report",
            "self_report_status": "new",
            "incident_time": datetime(2026, 4, 1),
            "incident_location": "CA",
        }),
        _FakeDoc("r2", {
            "type": "self_report",
            "self_report_status": "new",
            "incident_time": datetime(2026, 5, 1),
            "incident_location": "CA",
        }),
        _FakeDoc("r3", {
            "type": "self_report",
            "self_report_status": "rejected",
            "incident_time": datetime(2026, 6, 1),
            "incident_location": "CA",
        }),
        _FakeDoc("r4", {
            "type": "self_report",
            "self_report_status": "new",
            "incident_time": datetime(2026, 7, 1),
            "incident_location": "NY",
        }),
    ]
    _setup_fake_firestore(monkeypatch, docs)

    res = inc_module.queryIncidents(
        start=datetime(2026, 1, 1),
        end=datetime(2026, 12, 31),
        state="CA",
        type="self_report",
        self_report_status="new",
        page_size=1,
    )

    assert [i["id"] for i in res["incidents"]] == ["r2"]
    assert res["pagination"]["has_next"] is True
    assert res["pagination"]["next_cursor"] == {"id": "r2"}
