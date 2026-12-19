"""Security behaviour: headers, CSRF and origin checks, rate limits, sessions, passwords,
sign-up control and the admin command line."""
import re
import sqlite3
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import main, manage
from conftest import HDR, PW

STATIC = Path(main.__file__).parent / "static"


def register(c, username="alice", password=PW):
    return c.post("/api/auth/register", json={"username": username, "password": password})


def login(c, username="alice", password=PW, **kw):
    return c.post("/api/auth/login", json={"username": username, "password": password}, **kw)


def sql(query, *args):
    conn = sqlite3.connect(main.db_path())
    try:
        out = conn.execute(query, args).fetchall()
        conn.commit()
        return out
    finally:
        conn.close()


# ---- response headers ------------------------------------------------------------------
def test_security_headers_on_pages_and_api(client):
    for path in ("/", "/api/shipments", "/app.js"):
        h = client.get(path).headers
        assert "script-src 'self'" in h["content-security-policy"]
        assert "frame-ancestors 'none'" in h["content-security-policy"]
        assert h["x-content-type-options"] == "nosniff" and h["x-frame-options"] == "DENY"
        assert h["referrer-policy"] == "no-referrer"


def test_api_responses_are_not_cached(client):
    assert client.get("/api/shipments").headers["cache-control"] == "no-store"
    assert client.get("/api/auth/me").headers["cache-control"] == "no-store"


def test_hsts_only_over_https(client):
    assert "strict-transport-security" not in client.get("/api/auth/me").headers
    secure = TestClient(main.app, headers=HDR, base_url="https://testserver")
    assert "max-age" in secure.get("/healthz").headers["strict-transport-security"]


def test_api_docs_are_off_by_default(client):
    assert client.get("/openapi.json").status_code == 404
    assert client.get("/docs").status_code == 404


def test_page_has_no_inline_script_style_or_handlers():
    html = (STATIC / "index.html").read_text()
    assert not re.search(r"<script(?![^>]*\bsrc=)", html) and "<style" not in html
    assert not re.search(r"\sstyle\s*=|\son[a-z]+\s*=", html)
    js = (STATIC / "app.js").read_text()
    assert not re.search(r"\sstyle\s*=|\son[a-z]+\s*=\s*[\"']|eval\(|document\.write|new Function", js)


FIELD = re.compile(r"\bs\.(ref|service|origin|destination|status|customer)\b")


def unescaped_fields(js: str) -> list[str]:
    """Every use of a shipment text field must sit inside esc(...), be a comparison, or be the
    key passed to history() (a lookup, never written into the page)."""
    bad = []
    for m in FIELD.finditer(js):
        before, after = js[max(0, m.start() - 4): m.start()], js[m.end(): m.end() + 3]
        if before.endswith(("esc(", "ory(")) or before.endswith("===") or after.startswith(("===", "!=="))or after.startswith(")==="):
            continue
        bad.append(m.group(0))
    return bad


def test_every_shipment_text_field_is_escaped_before_it_goes_into_html():
    assert unescaped_fields((STATIC / "app.js").read_text()) == []


def test_the_escape_check_really_catches_a_missing_esc():
    assert unescaped_fields('h+="<td>"+s.origin+"</td>"') == ["s.origin"]
    assert unescaped_fields('h+="<td>"+esc(s.origin)+"</td>"') == []


# ---- request size, CSRF, origin ---------------------------------------------------------
def test_oversized_body_is_refused(client):
    r = client.post("/api/shipments", content=b"{" + b" " * 40_000 + b"}", headers={"Content-Type": "application/json"})
    assert r.status_code == 413


@pytest.mark.parametrize("origin,ok", [
    ("http://testserver", True), ("http://evil.example", False), ("null", False),
    ("http://testserver.evil.example", False), ("https://testserver", True)])
def test_origin_header_must_match_our_host(client, origin, ok):
    r = client.post("/api/auth/logout-all", headers={"Origin": origin})
    assert (r.status_code == 200) == ok, r.text


def test_extra_origins_can_be_allowed(client, monkeypatch):
    monkeypatch.setenv("CLK_ALLOWED_ORIGINS", "desk.example.com")
    assert client.post("/api/auth/logout-all", headers={"Origin": "https://desk.example.com"}).status_code == 200


@pytest.mark.parametrize("method,path", [
    ("post", "/api/shipments"), ("post", "/api/shipments/CLK-48208/action"), ("patch", "/api/shipments/CLK-48208"),
    ("post", "/api/reset"), ("post", "/api/auth/password"), ("post", "/api/auth/logout-all"),
    ("post", "/api/auth/logout"), ("post", "/api/auth/register")])
def test_every_write_route_needs_the_csrf_header(client, method, path):
    bare = TestClient(main.app, cookies=client.cookies)        # signed in, but no X-Requested-With
    assert getattr(bare, method)(path, json={}).status_code == 403
    assert client.get("/api/auth/me").status_code == 200       # and nothing happened to the session


def test_get_requests_cannot_change_data(client):
    before = client.get("/api/shipments").json()
    for path in ("/api/reset", "/api/auth/logout-all", "/api/shipments/CLK-48208/action"):
        assert client.get(path).status_code in (404, 405)
    assert client.get("/api/shipments").json() == before


# ---- cookies ----------------------------------------------------------------------------
def test_cookie_secure_follows_https_or_setting(anon, monkeypatch):
    assert "secure" not in register(anon, "a1a").headers["set-cookie"].lower()
    monkeypatch.setenv("CLK_COOKIE_SECURE", "1")
    assert "secure" in register(TestClient(main.app, headers=HDR), "b2b").headers["set-cookie"].lower()
    monkeypatch.delenv("CLK_COOKIE_SECURE")
    https = TestClient(main.app, headers=HDR, base_url="https://testserver")
    assert "secure" in register(https, "c3c").headers["set-cookie"].lower()


def test_session_cap_per_user(anon, make_client):
    register(anon)
    for _ in range(main.MAX_SESSIONS_PER_USER + 4):
        assert login(make_client()).status_code == 200
    assert sql("SELECT COUNT(*) FROM sessions")[0][0] <= main.MAX_SESSIONS_PER_USER


def test_new_login_gets_a_new_token(anon, make_client):
    register(anon)
    c = make_client()
    login(c)
    first = c.cookies.get("clk_session")
    login(c)
    assert c.cookies.get("clk_session") != first and first != anon.cookies.get("clk_session")


# ---- passwords --------------------------------------------------------------------------
@pytest.mark.parametrize("pw", ["          ", "aaaaaaaaaaaa", "abababababab", "\t\t\t\t\t\t\t\t\t\t\t"])
def test_blank_or_repetitive_passwords_are_rejected(anon, pw):
    r = register(anon, "alice", pw)
    assert r.status_code == 422 and "password" in r.json()["detail"]["errors"]


def test_change_password_flow(anon, make_client):
    register(anon)
    other = make_client()
    login(other)
    new = "a-brand-new-pass-7"
    r = anon.post("/api/auth/password", json={"current_password": PW, "new_password": new})
    assert r.status_code == 200
    assert anon.get("/api/auth/me").status_code == 200           # this device stays signed in
    assert other.get("/api/auth/me").status_code == 401          # every other session ended
    assert login(make_client(), password=PW).status_code == 401
    assert login(make_client(), password=new).status_code == 200


@pytest.mark.parametrize("cur,new,status,field", [
    ("wrong-password-1", "a-brand-new-pass-7", 401, None),
    (PW, "short", 422, "new_password"),
    (PW, PW, 422, "new_password"),
    (PW, "alice-is-my-name", 422, "new_password"),
    (PW, "password123", 422, "new_password")])
def test_change_password_rejections(anon, cur, new, status, field):
    register(anon)
    r = anon.post("/api/auth/password", json={"current_password": cur, "new_password": new})
    assert r.status_code == status
    if field:
        assert field in r.json()["detail"]["errors"]
    assert login(TestClient(main.app, headers=HDR)).status_code == 200      # old password still works


def test_change_password_is_rate_limited(anon):
    register(anon)
    for _ in range(main.MAX_FAILS):
        assert anon.post("/api/auth/password", json={"current_password": "nope-nope-nope", "new_password": "x"}).status_code == 401
    assert anon.post("/api/auth/password", json={"current_password": PW, "new_password": "a-brand-new-pass-7"}).status_code == 429


def test_change_password_requires_login(anon):
    assert anon.post("/api/auth/password", json={"current_password": PW, "new_password": PW}).status_code == 401


def test_logout_everywhere(anon, make_client):
    register(anon)
    other = make_client()
    login(other)
    assert anon.post("/api/auth/logout-all").status_code == 200
    assert other.get("/api/auth/me").status_code == 401 and anon.get("/api/auth/me").status_code == 401


# ---- brute force ---------------------------------------------------------------------------
def test_one_address_cannot_spray_many_usernames(anon, make_client, monkeypatch):
    monkeypatch.setattr(main, "IP_MAX_FAILS", 6)
    register(anon)
    c = make_client()
    for i in range(6):
        assert login(c, f"nobody{i}", "wrong-password-1").status_code == 401
    assert login(c, "alice", PW).status_code == 429               # the address is paused, even for a real user


def test_distributed_guessing_at_one_user_is_stopped(anon, make_client, monkeypatch):
    monkeypatch.setenv("CLK_TRUST_PROXY", "1")
    monkeypatch.setattr(main, "USER_MAX_FAILS", 6)
    register(anon)
    c = make_client()
    for i in range(6):                                           # six different addresses, one failure each
        assert login(c, password="wrong-password-1", headers={"X-Forwarded-For": f"10.0.0.{i}"}).status_code == 401
    assert login(c, headers={"X-Forwarded-For": "10.0.0.99"}).status_code == 429


def test_forwarded_header_is_ignored_unless_proxy_is_trusted(anon, make_client):
    register(anon)
    c = make_client()
    for i in range(main.MAX_FAILS):                              # attacker rotates a fake address
        login(c, password="wrong-password-1", headers={"X-Forwarded-For": f"10.0.0.{i}"})
    assert login(c, headers={"X-Forwarded-For": "10.9.9.9"}).status_code == 429


def test_lock_expires_after_the_window(anon, make_client, monkeypatch):
    register(anon)
    c = make_client()
    for _ in range(main.MAX_FAILS):
        login(c, password="wrong-password-1")
    assert login(c).status_code == 429
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + main.LOCK_SECONDS + 1)
    assert login(c).status_code == 200


def test_signup_is_rate_limited_per_address(anon, make_client, monkeypatch):
    monkeypatch.setattr(main, "REGISTER_LIMIT", 3)
    codes = [register(make_client(), f"user{i}x").status_code for i in range(5)]
    assert codes == [201, 201, 201, 429, 429]


def test_limiter_memory_is_bounded():
    lim = main.Limiter(max_keys=100)
    for i in range(5_000):
        lim.hit(f"random-user-{i}")
    assert len(lim.hits) <= 100


def test_limiter_forgets_old_entries_and_drops_empty_keys():
    lim = main.Limiter()
    lim.hits["k"] = [time.time() - 1000]
    assert lim.recent("k", 300) == 0 and "k" not in lim.hits


# ---- sign-up control, reset, admin -------------------------------------------------------
def test_signup_can_be_closed(anon, monkeypatch):
    monkeypatch.setenv("CLK_ALLOW_REGISTRATION", "0")
    assert register(anon).status_code == 403
    assert anon.get("/api/config").json()["registration"] is False
    assert sql("SELECT COUNT(*) FROM users")[0][0] == 0


def test_reset_can_be_turned_off_even_for_admins(client, monkeypatch):
    monkeypatch.setenv("CLK_ALLOW_RESET", "0")
    assert client.post("/api/reset").status_code == 403
    assert client.get("/api/config").json()["reset"] is False


def test_admin_name_in_config_gets_admin_only_by_exact_name(anon, make_client):
    assert register(anon, "tester").json()["role"] == "admin"
    assert register(make_client(), "tester2").json()["role"] == "dispatcher"
    assert register(make_client(), "my.tester").json()["role"] == "dispatcher"


def test_blocked_user_cannot_use_a_session_or_sign_in(anon, make_client):
    register(anon)
    sql("UPDATE users SET active=0")
    assert anon.get("/api/shipments").status_code == 401
    r = login(make_client())
    assert r.status_code == 401 and r.json()["detail"] == "Invalid username or password."


def test_unknown_routes_and_methods_do_not_leak_details(client):
    assert client.get("/api/nothing").status_code == 404
    assert client.delete("/api/shipments").status_code == 405


def test_stored_script_text_is_returned_as_plain_data(client):
    payload = "<img src=x onerror=alert(1)>"
    body = {"reference": "CLK-50000", "service": "LTL", "origin": payload, "destination": "B",
            "pickup": "2099-01-01", "eta": "2099-01-03", "customer": payload}
    assert client.post("/api/shipments", json=body).status_code == 201
    r = client.get("/api/shipments")
    assert r.headers["content-type"].startswith("application/json")
    assert payload in r.text


# ---- command line --------------------------------------------------------------------------
def cli(*argv, pw=PW):
    return manage.run(list(argv), getpw=lambda _prompt: pw)


def test_cli_creates_users_that_can_sign_in(anon, make_client, monkeypatch):
    monkeypatch.setenv("CLK_ALLOW_REGISTRATION", "0")
    assert cli("create-user", "Boss", "--admin") == 0
    r = login(make_client(), "boss")
    assert r.status_code == 200 and r.json()["role"] == "admin"


def test_cli_rejects_weak_passwords_and_duplicates(anon, capsys):
    assert cli("create-user", "carol", pw="short") == 1
    assert cli("create-user", "carol") == 0
    assert cli("create-user", "carol") == 1
    assert cli("create-user", "x") == 1
    assert "taken" in capsys.readouterr().err


def test_cli_password_mismatch_aborts(anon):
    answers = iter(["first-password-1", "different-pass-2"])
    with pytest.raises(SystemExit):
        manage.run(["create-user", "dan"], getpw=lambda _p: next(answers))


def test_cli_reset_password_ends_sessions(anon, make_client):
    register(anon)
    assert cli("reset-password", "alice", pw="a-brand-new-pass-7") == 0
    assert anon.get("/api/auth/me").status_code == 401
    assert login(make_client(), password="a-brand-new-pass-7").status_code == 200


def test_cli_deactivate_and_activate(anon, make_client):
    register(anon)
    assert cli("deactivate", "alice") == 0
    assert anon.get("/api/auth/me").status_code == 401 and login(make_client()).status_code == 401
    assert cli("activate", "alice") == 0
    assert login(make_client()).status_code == 200


def test_cli_never_removes_the_last_admin(anon, capsys):
    register(anon, "tester")
    assert cli("set-role", "tester", "dispatcher") == 1
    assert cli("deactivate", "tester") == 1
    assert "only active admin" in capsys.readouterr().err
    cli("create-user", "second", "--admin")
    assert cli("set-role", "tester", "dispatcher") == 0


def test_cli_unknown_user_and_list(anon, capsys):
    assert cli("set-role", "ghost", "admin") == 1
    register(anon)
    assert cli("list-users") == 0
    assert "alice" in capsys.readouterr().out
