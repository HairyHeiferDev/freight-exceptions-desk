import pytest


def by_ref(client, ref):
    return next(s for s in client.get("/api/shipments").json()["shipments"] if s["ref"] == ref)


def test_seed_summary(client):
    s = client.get("/api/shipments").json()["summary"]
    assert s == {"active": 10, "late": 2, "no_pod": 2, "at_risk": 2}


def test_filters_and_search(client):
    ltl = client.get("/api/shipments", params={"svc": "LTL"}).json()["shipments"]
    assert ltl and all(s["service"] == "LTL" for s in ltl)
    ex = client.get("/api/shipments", params={"exceptions": True}).json()["shipments"]
    assert ex and all(s["flags"] for s in ex)
    hit = client.get("/api/shipments", params={"q": "ironbridge"}).json()["shipments"]
    assert {s["customer"] for s in hit} == {"Ironbridge Steel"}


def test_sort_most_urgent_puts_flagged_first(client):
    items = client.get("/api/shipments", params={"sort": "flags"}).json()["shipments"]
    assert items[0]["flags"]


def test_delivery_without_pod_is_flagged_then_cleared(client):
    assert client.post("/api/shipments/CLK-48206/action", json={"action": "done"}).status_code == 200
    assert [f["label"] for f in by_ref(client, "CLK-48206")["flags"]] == ["No POD"]
    assert client.post("/api/shipments/CLK-48206/action", json={"action": "pod"}).status_code == 200
    assert by_ref(client, "CLK-48206")["flags"] == []


def test_invalid_transition_is_rejected(client):
    r = client.post("/api/shipments/CLK-48208/action", json={"action": "done"})
    assert r.status_code == 409
    assert client.post("/api/shipments/CLK-99999/action", json={"action": "pick"}).status_code == 404


@pytest.mark.parametrize("patch,field", [
    ({"reference": "BAD-1"}, "reference"),
    ({"reference": "CLK-48201"}, "reference"),
    ({"destination": "Toronto"}, "destination"),
    ({"eta": "2020-01-01"}, "eta"),
    ({"pickup": ""}, "pickup"),
])
def test_validation_errors(client, patch, field):
    body = {"reference": "CLK-50000", "service": "LTL", "origin": "Toronto",
            "destination": "Montreal", "pickup": "2030-01-01", "eta": "2030-01-03"}
    body.update(patch)
    r = client.post("/api/shipments", json=body)
    assert r.status_code == 422
    assert field in r.json()["detail"]["errors"]


def test_create_shipment(client):
    body = {"reference": "CLK-50000", "service": "Intermodal", "origin": "Toronto",
            "destination": "Calgary", "pickup": "2030-01-01", "eta": "2030-01-05"}
    r = client.post("/api/shipments", json=body)
    assert r.status_code == 201 and r.json()["status"] == "Booked"
    assert by_ref(client, "CLK-50000")["flags"] == []
