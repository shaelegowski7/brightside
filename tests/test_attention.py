"""Removing items from the Dashboard's Needs attention list (app/attention.py,
POST /dashboard/dismiss and /dashboard/restore)."""
from fastapi.testclient import TestClient

from app import attention, business_dashboard as bd, models
from app.main import app
from tests.conftest import AUTH_HEADERS, TEST_USER_EMAIL


def test_dismiss_records_who_and_replaces_an_earlier_removal(db_session):
    first = attention.dismiss(db_session, kind="listing_error", key="SKU-1", signature="Bad value",
                              title="Volvo manual", user_email="jac@example.com")
    assert first["dismissed_by"] == "jac@example.com" and first["key"] == "SKU-1"
    again = attention.dismiss(db_session, kind="listing_error", key="SKU-1", signature="Other error",
                              title="Volvo manual", user_email=TEST_USER_EMAIL)
    assert again["id"] == first["id"] and again["signature"] == "Other error"
    assert again["dismissed_by"] == TEST_USER_EMAIL
    assert db_session.query(models.AttentionDismissal).count() == 1


def test_dismiss_rejects_unknown_kind_and_blank_key(db_session):
    import pytest
    with pytest.raises(ValueError):
        attention.dismiss(db_session, kind="whatever", key="X", signature="", title=None, user_email="a@b.c")
    with pytest.raises(ValueError):
        attention.dismiss(db_session, kind="to_list", key="  ", signature="", title=None, user_email="a@b.c")


def test_restore_deletes(db_session):
    d = attention.dismiss(db_session, kind="to_list", key="B0X", signature="Not listed", title=None, user_email="a@b.c")
    attention.restore(db_session, d["id"])
    assert attention.list_dismissals(db_session) == []
    import pytest
    with pytest.raises(attention.DismissalNotFound):
        attention.restore(db_session, d["id"])


def test_endpoints(db_session, monkeypatch):
    from app import seller_central as sc
    client = TestClient(app)
    body = {"kind": "listing_error", "key": "SKU-1", "signature": "Bad value", "title": "Volvo manual"}
    assert client.post("/dashboard/dismiss", json=body).status_code == 401
    assert client.post("/dashboard/restore", json={"id": 1}).status_code == 401

    resp = client.post("/dashboard/dismiss", headers=AUTH_HEADERS, json=body)
    assert resp.status_code == 200
    removed = resp.json()["dismissed"]
    assert len(removed) == 1 and removed[0]["dismissed_by"] == TEST_USER_EMAIL and removed[0]["title"] == "Volvo manual"
    assert client.post("/dashboard/dismiss", headers=AUTH_HEADERS, json={**body, "kind": "nope"}).status_code == 422

    # The dashboard carries the removals so the app can hide those items.
    monkeypatch.setattr(sc, "fba_inventory", lambda: sc.Page([]))
    monkeypatch.setattr(sc, "listings", lambda: sc.Page([]))
    monkeypatch.setattr(sc, "recent_orders", lambda: sc.Page([]))
    monkeypatch.setattr(bd, "get_config", lambda: {"dashboard": {"sheet_id": ""}})
    bd._cache.clear()
    dash = client.get("/dashboard.json", headers=AUTH_HEADERS).json()
    assert [d["key"] for d in dash["dismissed"]] == ["SKU-1"]
    assert "dismissed" not in bd.get_dashboard()      # the shared cache itself isn't touched

    resp = client.post("/dashboard/restore", headers=AUTH_HEADERS, json={"id": removed[0]["id"]})
    assert resp.status_code == 200 and resp.json()["dismissed"] == []
    assert client.post("/dashboard/restore", headers=AUTH_HEADERS, json={"id": removed[0]["id"]}).status_code == 404
    bd._cache.clear()
