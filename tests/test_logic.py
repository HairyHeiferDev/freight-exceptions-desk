"""Business rules and the features added in the second pass: pickup-based risk flag,
strict dates, workflow (including cancel), ETA revision, history, paging and CSV export."""
import sqlite3
from datetime import date, timedelta

import pytest

from app import main

HDR = {"X-Requested-With": "XMLHttpRequest"}
T = date.today()
BASE = {"reference": "CLK-50000", "service": "LTL", "origin": "Toronto",
        "destination": "Montreal", "pickup": (T + timedelta(days=3)).isoformat(),
        "eta": (T + timedelta(days=5)).isoformat()}


def post(c, **patch):
    return c.post("/api/shipments", json={**BASE, **patch})


def errors(r):
    assert r.status_code == 422, r.text
    return r.json()["detail"]["errors"]


def make_row(status, pickup_off, eta_off, pod=0):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE s (status, pickup, eta, pod)")
    conn.execute("INSERT INTO s VALUES (?,?,?,?)", (
        status, (T + timedelta(days=pickup_off)).isoformat(), (T + timedelta(days=eta_off)).isoformat(), pod))
    return conn.execute("SELECT * FROM s").fetchone()


# ---- exception flags: the pickup rule used to look at the ETA (bug) ----------------------
@pytest.mark.parametrize("status,pickup,eta,pod,expected", [
    ("Booked", 5, 1, 0, []),                              # ETA soon but pickup is days away: not at risk
    ("Booked", 5, 6, 0, []),
    ("Booked", 1, 2, 0, []),
    ("Booked", 0, 3, 0, ["Pickup at risk"]),              # pickup is today: at risk even if ETA is far off
    ("Booked", 0, 1, 0, ["Pickup at risk"]),
    ("Booked", -2, 3, 0, ["Pickup overdue 2 d"]),
    ("Booked", -3, -1, 0, ["Late 1 d", "Pickup overdue 3 d"]),
    ("In transit", -2, 0, 0, []),
    ("In transit", -2, -1, 0, ["Late 1 d"]),
    ("At terminal", -2, -4, 0, ["Late 4 d"]),
    ("At rail ramp", -9, -1, 1, ["Late 1 d"]),
    ("Delivered", -5, -1, 0, ["No POD"]),                 # delivered late is not "late" any more
    ("Delivered", -5, -1, 1, []),
    ("Cancelled", 0, -5, 0, []),                          # cancelled never raises exceptions
    ("Cancelled", -4, -9, 1, []),
])
def test_flags(status, pickup, eta, pod, expected):
    assert [f["label"] for f in main.flags(make_row(status, pickup, eta, pod), T)] == expected


def test_every_flag_has_a_summary_code():
    for f in main.flags(make_row("Booked", -3, -1), T):
        assert f["code"] in {"late", "no_pod", "at_risk"} and f["kind"] in {"late", "warn"}


# ---- workflow function ----------------------------------------------------------------
@pytest.mark.parametrize("status,pod,action,expected", [
    ("Booked", 0, "pick", ("In transit", 0)), ("Booked", 0, "cancel", ("Cancelled", 0)),
    ("Booked", 0, "done", None), ("Booked", 0, "pod", None),
    ("In transit", 0, "done", ("Delivered", 0)), ("In transit", 0, "cancel", None),
    ("In transit", 0, "pick", None), ("At terminal", 0, "done", ("Delivered", 0)),
    ("At rail ramp", 0, "done", ("Delivered", 0)),
    ("Delivered", 0, "pod", ("Delivered", 1)), ("Delivered", 1, "pod", None),
    ("Delivered", 0, "cancel", None), ("Cancelled", 0, "pick", None),
    ("Cancelled", 0, "cancel", None), ("Cancelled", 0, "pod", None),
])
def test_apply_action(status, pod, action, expected):
    assert main.apply_action(status, pod, action) == expected


# ---- strict input rules (bugs: Unicode digits, odd date formats, odd characters) ---------
@pytest.mark.parametrize("ref", ["CLK-٤٨٢٠١", "CLK-４８２０１", "CLK-4820\u0661"])
def test_reference_digits_must_be_ascii(client, ref):
    assert "reference" in errors(post(client, reference=ref))


@pytest.mark.parametrize("field,value", [
    ("pickup", "20991231"), ("pickup", "2099-W01-1"), ("pickup", "2099-12-31T00:00"),
    ("pickup", "٢٠٩٩-١٢-٣١"), ("eta", "20991231"), ("eta", "2099-W02-1")])
def test_only_plain_iso_dates_are_accepted(client, field, value):
    assert field in errors(post(client, **{field: value}))


def test_dates_are_stored_in_iso_form_so_sorting_works(client):
    r = post(client, pickup=f" {BASE['pickup']} ", eta=f"{BASE['eta']} ")
    assert r.status_code == 201 and r.json()["pickup"] == BASE["pickup"] and r.json()["eta"] == BASE["eta"]


@pytest.mark.parametrize("value", ["To\x00ronto", "To\nronto", "To\u202Eronto", "To\tronto"])
def test_control_characters_are_rejected_in_places(client, value):
    assert "origin" in errors(post(client, origin=value))


def test_eta_cannot_be_absurdly_far_after_pickup(client):
    far = (T + timedelta(days=3 + main.MAX_TRANSIT_DAYS + 1)).isoformat()
    assert "eta" in errors(post(client, eta=far))
    ok = (T + timedelta(days=3 + main.MAX_TRANSIT_DAYS)).isoformat()
    assert post(client, eta=ok).status_code == 201


def test_error_for_wrong_type_has_the_same_shape(client):
    assert "reference" in errors(client.post("/api/shipments", json={**BASE, "reference": 123}))
    assert "pickup" in errors(client.post("/api/shipments", json={k: v for k, v in BASE.items() if k != "pickup"}))


def test_non_json_body_is_a_422_not_a_500(client):
    r = client.post("/api/shipments", content=b"not json", headers={"Content-Type": "application/json"})
    assert r.status_code == 422


def test_customer_is_saved_or_defaulted_and_validated(client):
    assert post(client, customer=" Harbour Paper ").json()["customer"] == "Harbour Paper"
    assert post(client, reference="CLK-50001").json()["customer"] == "New customer"
    assert post(client, reference="CLK-50002", customer="   ").json()["customer"] == "New customer"
    assert "customer" in errors(post(client, reference="CLK-50003", customer="c" * 61))
    assert "customer" in errors(post(client, reference="CLK-50004", customer="bad\x07name"))


def test_search_finds_the_new_customer(client):
    post(client, customer="Zephyr Tiles")
    found = client.get("/api/shipments", params={"q": "zephyr"}).json()["shipments"]
    assert [s["ref"] for s in found] == ["CLK-50000"]


def test_duplicate_create_race_is_a_422_not_a_500(client, monkeypatch):
    monkeypatch.setattr(main, "validate", lambda p, existing: {})      # both requests passed the check
    r = post(client, reference="CLK-48201")
    assert "reference" in errors(r)
    assert len(client.get("/api/shipments").json()["shipments"]) == len(main.SEED)


# ---- cancel ----------------------------------------------------------------------------
def test_cancel_a_booking(client):
    r = client.post("/api/shipments/CLK-48208/action", json={"action": "cancel"})
    assert r.status_code == 200 and r.json()["status"] == "Cancelled" and r.json()["flags"] == []
    assert client.post("/api/shipments/CLK-48208/action", json={"action": "pick"}).status_code == 409
    assert client.post("/api/shipments/CLK-48208/action", json={"action": "cancel"}).status_code == 409


def test_cannot_cancel_a_shipment_that_has_left(client):
    assert client.post("/api/shipments/CLK-48206/action", json={"action": "cancel"}).status_code == 409


def test_cancelled_shipments_are_hidden_and_not_counted(client):
    before = client.get("/api/shipments").json()["summary"]
    client.post("/api/shipments/CLK-48209/action", json={"action": "cancel"})     # a booking at risk
    data = client.get("/api/shipments").json()
    assert "CLK-48209" not in {s["ref"] for s in data["shipments"]}
    assert data["summary"]["active"] == before["active"] - 1
    assert data["summary"]["at_risk"] == before["at_risk"] - 1
    shown = client.get("/api/shipments", params={"include_cancelled": True}).json()["shipments"]
    assert any(s["ref"] == "CLK-48209" and s["status"] == "Cancelled" for s in shown)


# ---- revise ETA ------------------------------------------------------------------------
def test_revise_eta_clears_late(client):
    new = (T + timedelta(days=2)).isoformat()
    r = client.patch("/api/shipments/CLK-48203", json={"eta": new})
    assert r.status_code == 200 and r.json()["eta"] == new and r.json()["flags"] == []


@pytest.mark.parametrize("eta,why", [
    ((T - timedelta(days=1)).isoformat(), "past"), ("", "empty"), ("soon", "text"),
    ("20300101", "format"), ((T + timedelta(days=main.MAX_TRANSIT_DAYS + 30)).isoformat(), "far")])
def test_revise_eta_validation(client, eta, why):
    assert "eta" in errors(client.patch("/api/shipments/CLK-48203", json={"eta": eta}))


def test_eta_must_stay_after_pickup(client):
    pickup = date.fromisoformat(next(s for s in client.get("/api/shipments").json()["shipments"]
                                     if s["ref"] == "CLK-48208")["pickup"])
    assert "eta" in errors(client.patch("/api/shipments/CLK-48208", json={"eta": pickup.isoformat()}))


@pytest.mark.parametrize("ref", ["CLK-48205", "CLK-48210"])
def test_cannot_revise_eta_of_delivered(client, ref):
    assert client.patch(f"/api/shipments/{ref}", json={"eta": (T + timedelta(days=9)).isoformat()}).status_code == 409


def test_revise_eta_unknown_and_malformed_references(client):
    ok = {"eta": (T + timedelta(days=9)).isoformat()}
    assert client.patch("/api/shipments/CLK-99999", json=ok).status_code == 404
    assert client.patch("/api/shipments/not-a-ref", json=ok).status_code == 404


# ---- history ---------------------------------------------------------------------------
def test_history_records_who_did_what(client):
    client.post("/api/shipments/CLK-48208/action", json={"action": "pick"})
    client.patch("/api/shipments/CLK-48208", json={"eta": (T + timedelta(days=9)).isoformat()})
    h = client.get("/api/shipments/CLK-48208").json()["history"]
    assert [e["action"] for e in h] == ["eta", "pick"]            # newest first
    assert all(e["actor"] == "tester" and e["at"] for e in h)
    assert "Booked to In transit" in h[1]["detail"]


def test_history_records_creation_and_failed_moves_leave_no_trace(client):
    post(client)
    client.post("/api/shipments/CLK-50000/action", json={"action": "done"})        # 409
    assert [e["action"] for e in client.get("/api/shipments/CLK-50000").json()["history"]] == ["created"]


def test_detail_for_unknown_or_malformed_reference_is_404(client):
    assert client.get("/api/shipments/CLK-99999").status_code == 404
    assert client.get("/api/shipments/%27%20OR%201=1").status_code == 404


def test_reset_clears_history(client):
    client.post("/api/shipments/CLK-48208/action", json={"action": "pick"})
    client.post("/api/reset")
    assert client.get("/api/shipments/CLK-48208").json()["history"] == []


# ---- paging, query limits ----------------------------------------------------------------
def test_paging(client):
    for i in range(5):
        post(client, reference=f"CLK-5100{i}")
    full = client.get("/api/shipments", params={"sort": "ref"}).json()
    assert full["total"] == len(main.SEED) + 5 == len(full["shipments"])
    page = client.get("/api/shipments", params={"sort": "ref", "limit": 3, "offset": 2}).json()
    assert page["total"] == full["total"]
    assert [s["ref"] for s in page["shipments"]] == [s["ref"] for s in full["shipments"]][2:5]
    assert client.get("/api/shipments", params={"offset": 999}).json()["shipments"] == []


@pytest.mark.parametrize("params", [{"limit": 0}, {"limit": 501}, {"offset": -1}, {"q": "x" * 101}])
def test_paging_and_search_limits(client, params):
    assert client.get("/api/shipments", params=params).status_code == 422


def test_summary_ignores_paging_and_filters(client):
    a = client.get("/api/shipments", params={"limit": 1, "svc": "LTL"}).json()["summary"]
    assert a == client.get("/api/shipments").json()["summary"]


# ---- CSV export --------------------------------------------------------------------------
def test_csv_export_matches_the_filters(client):
    r = client.get("/api/shipments.csv", params={"svc": "LTL", "exceptions": True})
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    assert "attachment" in r.headers["content-disposition"]
    lines = r.text.strip().splitlines()
    assert lines[0].startswith("reference,service")
    assert len(lines) - 1 == client.get("/api/shipments", params={"svc": "LTL", "exceptions": True}).json()["total"]


def test_csv_blocks_formula_injection(client):
    post(client, customer="=HYPERLINK(\"http://evil.example\",\"x\")")
    post(client, reference="CLK-50001", customer="@SUM(A1)", origin="-2+3")
    text = client.get("/api/shipments.csv").text
    assert "'=HYPERLINK" in text and "'@SUM" in text and "'-2+3" in text
    assert ",=HYPERLINK" not in text and ',"=HYPERLINK' not in text


def test_csv_requires_login(anon):
    assert anon.get("/api/shipments.csv").status_code == 401


# ---- business date -----------------------------------------------------------------------
def test_business_date_follows_CLK_TZ(monkeypatch):
    monkeypatch.setenv("CLK_TZ", "Pacific/Kiritimati")      # UTC+14
    east = main.today()
    monkeypatch.setenv("CLK_TZ", "Etc/GMT+12")              # UTC-12
    west = main.today()
    assert 1 <= (east - west).days <= 2


def test_public_helpers(anon):
    assert anon.get("/healthz").json() == {"ok": True}
    cfg = anon.get("/api/config").json()
    assert cfg["registration"] is True and cfg["services"] == list(main.SERVICES)
