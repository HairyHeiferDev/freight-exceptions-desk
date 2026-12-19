"""100 scenario tests. Expected results come from independent logic in this
file (not from app code), so a wrong rule in the app would be caught."""
from datetime import date, timedelta

import pytest

from app import main

SEED = main.SEED
BASE = {"reference": "CLK-50000", "service": "LTL", "origin": "Toronto",
        "destination": "Montreal", "pickup": "2030-01-01", "eta": "2030-01-03"}


def post(client, **patch):
    return client.post("/api/shipments", json={**BASE, **patch})


def check(r, bad):
    if bad is None:
        assert r.status_code == 201, r.text
    else:
        assert r.status_code == 422, r.text
        assert bad in r.json()["detail"]["errors"], r.text


def listing(client, **params):
    return client.get("/api/shipments", params=params).json()


def refs(data):
    return {s["ref"] for s in data["shipments"]}


# ---- independent oracle -------------------------------------------------
def oracle_flags(status, pickup_off, eta_off, pod):
    out = []
    if status != "Delivered" and eta_off < 0:
        out.append("late")
    if status == "Delivered" and not pod:
        out.append("nopod")
    if status == "Booked" and pickup_off <= 0:      # pickup due today or overdue
        out.append("risk")
    return out


def oracle_refs(svc="All", exceptions=False, q=""):
    q = q.strip().lower()
    out = set()
    for r, s, o, d, c, p, e, st, pod in SEED:
        if svc != "All" and s != svc:
            continue
        if exceptions and not oracle_flags(st, p, e, pod):
            continue
        if q and q not in " ".join([r, c, o, d]).lower():
            continue
        out.add(r)
    return out


# ---- 1. reference rules (14) ----------------------------------------------
REF_CASES = [
    ("CLK-50000", None), ("CLK-00000", None), (" CLK-50001 ", None),
    ("clk-50000", "reference"), ("CLK-5000", "reference"), ("CLK-500000", "reference"),
    ("CLK50000", "reference"), ("", "reference"), ("   ", "reference"),
    ("CLK-5000A", "reference"), ("XYZ-50000", "reference"), ("CLK-50 000", "reference"),
    ("CLK-48201", "reference"), ("CLK--5000", "reference"),
]


@pytest.mark.parametrize("ref,bad", REF_CASES)
def test_reference_rules(client, ref, bad):
    check(post(client, reference=ref), bad)


# ---- 2. service rules (6) --------------------------------------------------
@pytest.mark.parametrize("svc,bad", [
    ("LTL", None), ("Truckload", None), ("Intermodal", None),
    ("ltl", "service"), ("Air", "service"), ("", "service")])
def test_service_rules(client, svc, bad):
    check(post(client, service=svc), bad)


# ---- 3. origin and destination rules (12) ----------------------------------
@pytest.mark.parametrize("o,d,bad", [
    ("Toronto", "Montreal", None), ("Toronto", "Toronto", "destination"),
    ("toronto", "TORONTO", "destination"), ("Toronto ", "Toronto", "destination"),
    ("", "Montreal", "origin"), ("   ", "Montreal", "origin"),
    ("Toronto", "", "destination"), ("Toronto", "   ", "destination"),
    ("Montréal", "Québec", None), ("A" * 200, "B" * 200, "origin"),
    ("<script>alert(1)</script>", "Montreal", None),
    ("Robert'); DROP TABLE shipments;--", "Montreal", None)])
def test_location_rules(client, o, d, bad):
    check(post(client, origin=o, destination=d), bad)


# ---- 4. date rules (13) ----------------------------------------------------
@pytest.mark.parametrize("p,e,bad", [
    ("2030-01-01", "2030-01-03", None), ("2030-01-01", "2030-01-01", "eta"),
    ("2030-01-05", "2030-01-01", "eta"), ("", "2030-01-03", "pickup"),
    ("2030-01-01", "", "eta"), ("", "", "pickup"),
    ("not-a-date", "2030-01-03", "pickup"), ("2030-01-01", "2030-13-01", "eta"),
    ("2030-02-30", "2030-03-05", "pickup"), ("01/01/2030", "2030-01-05", "pickup"),
    ("2020-01-01", "2020-01-05", "pickup"), ("2030-01-01", "2030-01-02", None),
    ("2030-12-31", "2031-01-01", None)])
def test_date_rules(client, p, e, bad):
    check(post(client, pickup=p, eta=e), bad)


# ---- 5. filters and search (20) --------------------------------------------
FILTERS = [
    dict(svc="LTL"), dict(svc="Truckload"), dict(svc="Intermodal"), dict(svc="All"),
    dict(exceptions=True),
    dict(exceptions=True, svc="LTL"), dict(exceptions=True, svc="Truckload"),
    dict(exceptions=True, svc="Intermodal"),
    dict(q="northfield"), dict(q="NORTHFIELD"), dict(q="ironbridge"), dict(q="concord"),
    dict(q="CLK-4821"), dict(q="montreal"), dict(q=" montreal "), dict(q="zzz"),
    dict(q=""), dict(q="' OR 1=1 --"), dict(q="%"),
]


@pytest.mark.parametrize("params", FILTERS, ids=lambda p: str(p))
def test_filters_match_oracle(client, params):
    assert refs(listing(client, **params)) == oracle_refs(**params)


# ---- 6. sorting (6) ----------------------------------------------------------
def test_sort_eta(client):
    etas = [s["eta"] for s in listing(client, sort="eta")["shipments"]]
    assert etas == sorted(etas)


def test_sort_ref(client):
    r = [s["ref"] for s in listing(client, sort="ref")["shipments"]]
    assert r == sorted(r)


def test_sort_flags_most_urgent_first(client):
    counts = [len(s["flags"]) for s in listing(client, sort="flags")["shipments"]]
    assert counts == sorted(counts, reverse=True) and counts[0] >= 1


def test_default_sort_is_eta(client):
    assert [s["ref"] for s in listing(client)["shipments"]] == \
           [s["ref"] for s in listing(client, sort="eta")["shipments"]]


def test_unknown_service_filter_rejected(client):
    assert client.get("/api/shipments", params={"svc": "Air"}).status_code == 422


def test_invalid_sort_rejected(client):
    assert client.get("/api/shipments", params={"sort": "price"}).status_code == 422


def test_flags_sort_ties_broken_by_eta(client):
    items = listing(client, sort="flags")["shipments"]
    for a, b in zip(items, items[1:]):
        if len(a["flags"]) == len(b["flags"]):
            assert a["eta"] <= b["eta"]


# ---- 7. workflow rules: every action on every status (18) + bad input (3) --
STATES = [("CLK-48208", "Booked"), ("CLK-48206", "In transit"), ("CLK-48213", "At terminal"),
          ("CLK-48204", "At rail ramp"), ("CLK-48205", "Delivered, no POD"),
          ("CLK-48210", "Delivered, POD")]


def allowed(action, label):
    return ((action == "pick" and label == "Booked")
            or (action == "done" and label in ("In transit", "At terminal", "At rail ramp"))
            or (action == "pod" and label == "Delivered, no POD"))


@pytest.mark.parametrize("action", ["pick", "done", "pod"])
@pytest.mark.parametrize("ref,label", STATES)
def test_action_matrix(client, ref, label, action):
    r = client.post(f"/api/shipments/{ref}/action", json={"action": action})
    assert r.status_code == (200 if allowed(action, label) else 409), r.text


def test_unknown_reference_404(client):
    assert client.post("/api/shipments/CLK-99999/action", json={"action": "pick"}).status_code == 404


def test_unknown_action_422(client):
    assert client.post("/api/shipments/CLK-48208/action", json={"action": "teleport"}).status_code == 422


def test_empty_action_body_422(client):
    assert client.post("/api/shipments/CLK-48208/action", json={}).status_code == 422


# ---- 8. end-to-end behaviour (8) ---------------------------------------------
def test_full_lifecycle(client):
    ref = "CLK-48208"
    for action in ("pick", "done"):
        assert client.post(f"/api/shipments/{ref}/action", json={"action": action}).status_code == 200
    item = next(s for s in listing(client)["shipments"] if s["ref"] == ref)
    assert [f["label"] for f in item["flags"]] == ["No POD"]
    client.post(f"/api/shipments/{ref}/action", json={"action": "pod"})
    item = next(s for s in listing(client)["shipments"] if s["ref"] == ref)
    assert item["status"] == "Delivered" and item["pod"] and item["flags"] == []


def test_double_pick_is_rejected(client):
    assert client.post("/api/shipments/CLK-48208/action", json={"action": "pick"}).status_code == 200
    assert client.post("/api/shipments/CLK-48208/action", json={"action": "pick"}).status_code == 409


def test_summary_updates_after_actions(client):
    before = listing(client)["summary"]
    client.post("/api/shipments/CLK-48206/action", json={"action": "done"})
    after = listing(client)["summary"]
    assert after["active"] == before["active"] - 1 and after["no_pod"] == before["no_pod"] + 1
    client.post("/api/shipments/CLK-48209/action", json={"action": "pick"})
    assert listing(client)["summary"]["at_risk"] == before["at_risk"] - 1


def test_reset_restores_sample_data(client):
    post(client, reference="CLK-50999")
    client.post("/api/shipments/CLK-48206/action", json={"action": "done"})
    assert client.post("/api/reset").status_code == 200
    data = listing(client)
    assert "CLK-50999" not in refs(data) and data["summary"] == \
        {"active": 10, "late": 2, "no_pod": 2, "at_risk": 2}


def test_new_booking_due_tomorrow_is_at_risk(client):
    t = date.today()
    r = post(client, reference="CLK-50100", pickup=t.isoformat(), eta=(t + timedelta(days=1)).isoformat())
    assert [f["label"] for f in r.json()["flags"]] == ["Pickup at risk"]


def test_failed_create_does_not_insert(client):
    before = len(listing(client)["shipments"])
    assert post(client, reference="nope").status_code == 422
    assert len(listing(client)["shipments"]) == before


def test_sql_in_input_is_stored_as_text(client):
    evil = "Robert'); DROP TABLE shipments;--"
    assert post(client, origin=evil).status_code == 201
    data = listing(client)
    assert len(data["shipments"]) == len(SEED) + 1
    assert any(s["origin"] == evil for s in data["shipments"])


def test_front_end_is_served(client):
    r = client.get("/")
    assert r.status_code == 200 and "Freight exceptions desk" in r.text
