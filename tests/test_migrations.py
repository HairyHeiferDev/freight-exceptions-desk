"""Schema versioning: databases made by the first version of the app upgrade in place."""
import sqlite3

import pytest
from fastapi.testclient import TestClient

from app import main
from conftest import HDR

OLD_SCHEMA = """
CREATE TABLE shipments (ref TEXT PRIMARY KEY, service TEXT NOT NULL, origin TEXT NOT NULL,
    destination TEXT NOT NULL, customer TEXT NOT NULL, pickup TEXT NOT NULL, eta TEXT NOT NULL,
    status TEXT NOT NULL, pod INTEGER NOT NULL DEFAULT 0);
CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE NOT NULL,
    pw_hash TEXT NOT NULL, role TEXT NOT NULL, created TEXT NOT NULL);
CREATE TABLE sessions (token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL, expires REAL NOT NULL);
"""


@pytest.fixture()
def old_db(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    monkeypatch.setenv("CLK_DB", str(path))
    monkeypatch.setattr(main, "SCRYPT_N", 2 ** 4)
    conn = sqlite3.connect(path)
    conn.executescript(OLD_SCHEMA)
    conn.execute("INSERT INTO shipments VALUES ('CLK-11111','LTL','A','B','Old Co','2030-01-01','2030-01-03','Booked',0)")
    conn.execute("INSERT INTO users(username, pw_hash, role, created) VALUES ('legacy', ?, 'admin', '2025-01-01')",
                 (main.hash_password("legacy-password-1"),))
    conn.commit()
    conn.close()
    return path


def table_names(path):
    conn = sqlite3.connect(path)
    try:
        return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()


def version(path):
    conn = sqlite3.connect(path)
    try:
        return conn.execute("PRAGMA user_version").fetchone()[0]
    finally:
        conn.close()


def test_old_database_upgrades_and_keeps_its_data(old_db):
    assert version(old_db) == 0
    main.init_db()
    assert version(old_db) == 2 and "events" in table_names(old_db)
    conn = sqlite3.connect(old_db)
    assert conn.execute("SELECT ref FROM shipments").fetchall() == [("CLK-11111",)]   # not re-seeded
    assert conn.execute("SELECT username, role, active FROM users").fetchall() == [("legacy", "admin", 1)]
    conn.close()


def test_old_users_can_still_sign_in_after_upgrade(old_db):
    main.init_db()
    c = TestClient(main.app, headers=HDR)
    r = c.post("/api/auth/login", json={"username": "legacy", "password": "legacy-password-1"})
    assert r.status_code == 200 and r.json()["role"] == "admin"
    assert [s["ref"] for s in c.get("/api/shipments").json()["shipments"]] == ["CLK-11111"]


def test_migrating_twice_changes_nothing(old_db):
    main.init_db()
    main.init_db()
    assert version(old_db) == 2


def test_fresh_database_is_created_at_the_current_version(tmp_path, monkeypatch):
    path = tmp_path / "fresh.db"
    monkeypatch.setenv("CLK_DB", str(path))
    main.init_db()
    assert version(path) == 2 and {"shipments", "users", "sessions", "events"} <= table_names(path)
    conn = sqlite3.connect(path)
    assert conn.execute("SELECT COUNT(*) FROM shipments").fetchone()[0] == len(main.SEED)
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    conn.close()


def test_a_database_from_a_newer_app_is_refused(tmp_path, monkeypatch):
    path = tmp_path / "future.db"
    monkeypatch.setenv("CLK_DB", str(path))
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA user_version = 99")
    conn.commit()
    conn.close()
    with pytest.raises(RuntimeError):
        main.init_db()


def test_seeding_can_be_turned_off(tmp_path, monkeypatch):
    monkeypatch.setenv("CLK_DB", str(tmp_path / "empty.db"))
    monkeypatch.setenv("CLK_SEED", "0")
    main.init_db()
    conn = sqlite3.connect(tmp_path / "empty.db")
    assert conn.execute("SELECT COUNT(*) FROM shipments").fetchone()[0] == 0
    conn.close()


def test_reset_is_one_transaction_and_keeps_accounts(client):
    client.post("/api/shipments/CLK-48208/action", json={"action": "pick"})
    assert client.post("/api/reset").status_code == 200
    assert client.get("/api/auth/me").json()["username"] == "tester"        # still signed in
    assert next(s for s in client.get("/api/shipments").json()["shipments"]
                if s["ref"] == "CLK-48208")["status"] == "Booked"


def test_bad_timezone_fails_at_startup(monkeypatch, tmp_path):
    monkeypatch.setenv("CLK_DB", str(tmp_path / "x.db"))
    monkeypatch.setenv("CLK_TZ", "Mars/Olympus")
    with pytest.raises(Exception):
        with TestClient(main.app):
            pass


def test_startup_creates_the_database(tmp_path, monkeypatch):
    monkeypatch.setenv("CLK_DB", str(tmp_path / "boot.db"))
    with TestClient(main.app) as c:
        assert c.get("/healthz").json() == {"ok": True}
    assert (tmp_path / "boot.db").exists()
