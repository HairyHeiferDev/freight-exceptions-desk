"""Login, registration, sessions, access control and the two validation fixes."""
import hashlib
import sqlite3
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from app import main
from conftest import HDR, PW

BASE = {"reference": "CLK-50000", "service": "LTL", "origin": "Toronto",
        "destination": "Montreal", "pickup": "2030-01-01", "eta": "2030-01-03"}


def register(c, username="alice", password=PW):
    return c.post("/api/auth/register", json={"username": username, "password": password})


def login(c, username="alice", password=PW):
    return c.post("/api/auth/login", json={"username": username, "password": password})


def check(r, bad):
    if bad is None:
        assert r.status_code == 201, r.text
    else:
        assert r.status_code == 422 and bad in r.json()["detail"]["errors"], r.text


def rows(sql, *args):
    conn = sqlite3.connect(main.db_path())
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


# ---- registration: username rules (8) ------------------------------------
@pytest.mark.parametrize("u,bad", [
    ("alice", None), ("A.Li-ce_1", None), ("ab", "username"), ("a" * 31, "username"),
    ("bad name", "username"), ("bob!", "username"), ("   ", "username"), ("ünïcode", "username")])
def test_username_rules(anon, u, bad):
    r = register(anon, u)
    check(r, bad)


# ---- registration: password rules (7) ------------------------------------
@pytest.mark.parametrize("pw,bad", [
    (PW, None), ("Ünïcode-pass-12", None), ("short1", "password"), ("x" * 129, "password"),
    ("alicealice99", "password"), ("password123", "password"), ("1234567890", "password")])
def test_password_rules(anon, pw, bad):
    check(register(anon, "alice", pw), bad)


def test_register_signs_you_in_and_hides_the_hash(anon):
    r = register(anon)
    assert r.json() == {"username": "alice", "role": "dispatcher"}
    assert "hash" not in r.text and "password" not in r.text
    assert anon.get("/api/auth/me").json()["username"] == "alice"


def test_duplicate_username_rejected_case_insensitively(anon):
    register(anon, "alice")
    r = register(TestClient(main.app, headers=HDR), "ALICE")
    assert r.status_code == 409 and "username" in r.json()["detail"]["errors"]


def test_admin_role_comes_from_server_config(anon):
    assert register(anon, "tester").json()["role"] == "admin"


def test_register_missing_field_is_422(anon):
    assert anon.post("/api/auth/register", json={"username": "alice"}).status_code == 422


# ---- login (6) -----------------------------------------------------------
def test_login_success(anon, make_client):
    register(anon)
    c = make_client()
    assert login(c).status_code == 200 and c.get("/api/auth/me").json()["username"] == "alice"


def test_login_is_case_insensitive_for_username(anon, make_client):
    register(anon)
    assert login(make_client(), "ALICE").status_code == 200


def test_wrong_password_and_unknown_user_give_the_same_message(anon, make_client):
    register(anon)
    a = login(make_client(), "alice", "wrong-password-1")
    b = login(make_client(), "nobody", "wrong-password-1")
    assert a.status_code == b.status_code == 401 and a.json() == b.json()


def test_login_missing_field_is_422(anon):
    assert anon.post("/api/auth/login", json={"username": "alice"}).status_code == 422


def test_overlong_password_is_rejected_quickly(anon):
    register(anon)
    assert login(TestClient(main.app, headers=HDR), "alice", "x" * 5000).status_code == 401


def test_two_sessions_are_independent(anon, make_client):
    register(anon)
    c2 = make_client()
    login(c2)
    anon.post("/api/auth/logout")
    assert anon.get("/api/auth/me").status_code == 401
    assert c2.get("/api/auth/me").status_code == 200


# ---- sessions and storage (6) ---------------------------------------------
def test_logout_ends_the_session(client):
    token = client.cookies.get("clk_session")
    assert client.post("/api/auth/logout").status_code == 200
    assert client.get("/api/auth/me").status_code == 401
    assert not rows("SELECT 1 FROM sessions WHERE token_hash=?", main.sha(token))


def test_session_token_is_stored_hashed(client):
    token = client.cookies.get("clk_session")
    stored = [r[0] for r in rows("SELECT token_hash FROM sessions")]
    assert token not in stored and hashlib.sha256(token.encode()).hexdigest() in stored


def test_cookie_flags(anon):
    h = register(anon).headers["set-cookie"].lower()
    assert "httponly" in h and "samesite=lax" in h and "path=/" in h


def test_expired_session_is_rejected(client):
    sqlite3.connect(main.db_path()).execute("UPDATE sessions SET expires=0").connection.commit()
    assert client.get("/api/auth/me").status_code == 401


def test_password_is_stored_as_salted_scrypt_hash(anon, make_client):
    register(anon, "alice")
    register(make_client(), "bob")
    h = [r[0] for r in rows("SELECT pw_hash FROM users ORDER BY id")]
    assert all(x.startswith("scrypt$") and PW not in x for x in h) and h[0] != h[1]


def test_forged_cookie_is_rejected(anon):
    anon.cookies.set("clk_session", "not-a-real-token")
    assert anon.get("/api/shipments").status_code == 401


# ---- access control (7) ---------------------------------------------------
@pytest.mark.parametrize("method,path", [
    ("get", "/api/shipments"), ("post", "/api/shipments"),
    ("post", "/api/shipments/CLK-48208/action"), ("post", "/api/reset"), ("get", "/api/auth/me")])
def test_endpoints_require_login(anon, method, path):
    assert getattr(anon, method)(path, **({"json": {}} if method == "post" else {})).status_code == 401


def test_reset_is_forbidden_for_dispatchers(anon, make_client):
    c = make_client()
    register(c, "dave")
    assert c.post("/api/reset").status_code == 403


def test_reset_works_for_admins(client):
    assert client.post("/api/reset").status_code == 200


# ---- brute force and CSRF (4) -------------------------------------------------
def test_lockout_after_repeated_failures_even_with_right_password(anon, make_client):
    register(anon)
    c = make_client()
    for _ in range(main.MAX_FAILS):
        assert login(c, "alice", "wrong-password-1").status_code == 401
    assert login(c).status_code == 429


def test_lockout_is_per_username(anon, make_client):
    register(anon, "alice")
    register(make_client(), "bob")
    c = make_client()
    for _ in range(main.MAX_FAILS):
        login(c, "alice", "wrong-password-1")
    assert login(c, "bob").status_code == 200


def test_successful_login_resets_the_failure_count(anon, make_client):
    register(anon)
    c = make_client()
    for _ in range(main.MAX_FAILS - 1):
        login(c, "alice", "wrong-password-1")
    assert login(c).status_code == 200
    for _ in range(main.MAX_FAILS - 1):
        login(c, "alice", "wrong-password-1")
    assert login(c).status_code == 200


def test_post_without_the_csrf_header_is_blocked(anon):
    r = TestClient(main.app).post("/api/auth/login", json={"username": "a", "password": "b"})
    assert r.status_code == 403


# ---- the two validation fixes (6) -------------------------------------------
def post(c, **patch):
    return c.post("/api/shipments", json={**BASE, **patch})


def test_pickup_today_is_allowed(client):
    t = date.today()
    check(post(client, pickup=t.isoformat(), eta=(t + timedelta(days=2)).isoformat()), None)


def test_pickup_yesterday_is_rejected(client):
    t = date.today()
    check(post(client, pickup=(t - timedelta(days=1)).isoformat(), eta=(t + timedelta(days=2)).isoformat()), "pickup")


@pytest.mark.parametrize("field,n,bad", [
    ("origin", 60, None), ("origin", 61, "origin"), ("destination", 60, None), ("destination", 61, "destination")])
def test_place_names_are_limited_to_60_characters(client, field, n, bad):
    check(post(client, **{field: "x" * n}), bad)


def test_over_long_name_is_not_saved(client):
    post(client, origin="x" * 500)
    assert all(len(s["origin"]) <= 60 for s in client.get("/api/shipments").json()["shipments"])
