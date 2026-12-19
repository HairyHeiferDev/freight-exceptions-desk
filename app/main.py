"""Freight exceptions desk: a small internal tool API.

Tracks LTL, truckload and intermodal shipments and flags the ones that need
attention (late, delivered without proof of delivery, pickup at risk).
All data is made-up sample data.
"""
import csv
import hashlib
import hmac
import io
import logging
import os
import re
import secrets
import sqlite3
import time
import unicodedata
from contextlib import asynccontextmanager, contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

log = logging.getLogger("clk")

SERVICES = ("LTL", "Truckload", "Intermodal")
REF_RE = re.compile(r"CLK-[0-9]{5}")          # used with fullmatch, ASCII digits only
DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
USER_RE = re.compile(r"[a-z0-9_.-]{3,30}")
IN_FLIGHT = ("In transit", "At terminal", "At rail ramp")
CLOSED = ("Delivered", "Cancelled")
MAX_PLACE = 60            # longest origin, destination or customer name
MAX_TRANSIT_DAYS = 120    # ETA may not be further than this after pickup
PICKUP_RISK_DAYS = 0      # a Booked shipment is "at risk" when pickup is within this many days
MAX_BODY = 32 * 1024      # largest request body accepted (bytes, from Content-Length)
COOKIE = "clk_session"
SESSION_HOURS = 8
MAX_SESSIONS_PER_USER = 10
MAX_FAILS, LOCK_SECONDS = 5, 300      # failed logins per username and address
IP_MAX_FAILS = 30                     # failed logins from one address, any username
USER_MAX_FAILS = 25                   # failed logins for one username, any address
REGISTER_LIMIT, REGISTER_WINDOW = 20, 600
SCRYPT_N = 2 ** 14        # password hashing cost (lowered in tests)
COMMON = {"password123", "1234567890", "qwertyuiop", "password12", "iloveyou12",
          "letmein123", "welcome123", "admin12345", "changeme123", "0123456789",
          "1q2w3e4r5t", "password1234", "qwerty12345", "abcdefghij", "1234567891",
          "passw0rd123", "adminadmin", "trustno1234", "football123", "monkey1234"}

# ref, service, origin, destination, customer, pickup offset, eta offset, status, pod
SEED = [
    ("CLK-48201", "Intermodal", "Toronto", "Vancouver", "Northfield Foods", -6, 1, "In transit", 0),
    ("CLK-48202", "LTL", "Concord", "Montreal", "Harbour Paper", -2, 0, "In transit", 0),
    ("CLK-48203", "Truckload", "Mississauga", "Chicago", "Lakeshore Auto Parts", -4, -1, "In transit", 0),
    ("CLK-48204", "Intermodal", "Montreal", "Calgary", "Ridgeway Lumber", -8, -2, "At rail ramp", 0),
    ("CLK-48205", "LTL", "Concord", "Halifax", "Bayview Pharma", -5, -1, "Delivered", 0),
    ("CLK-48206", "Truckload", "Brampton", "Detroit", "Ironbridge Steel", -1, 1, "In transit", 0),
    ("CLK-48207", "Intermodal", "Vancouver", "Toronto", "Pacific Home Goods", -3, 4, "In transit", 0),
    ("CLK-48208", "LTL", "Concord", "Winnipeg", "Maple Grove Foods", 0, 3, "Booked", 0),
    ("CLK-48209", "Truckload", "Toronto", "Montreal", "Northfield Foods", 0, 1, "Booked", 0),
    ("CLK-48210", "LTL", "Concord", "Ottawa", "Harbour Paper", -3, -1, "Delivered", 1),
    ("CLK-48211", "Intermodal", "Calgary", "Toronto", "Ridgeway Lumber", -7, -1, "Delivered", 1),
    ("CLK-48212", "Truckload", "Hamilton", "Atlanta", "Lakeshore Auto Parts", -2, 2, "In transit", 0),
    ("CLK-48213", "LTL", "Concord", "Moncton", "Bayview Pharma", -4, 0, "At terminal", 0),
    ("CLK-48214", "Intermodal", "Toronto", "Winnipeg", "Ironbridge Steel", -5, -3, "Delivered", 0),
]


# ---------- settings (read at call time so tests can change them) ----------
def env_on(name: str, default: str) -> bool:
    return os.environ.get(name, default) == "1"


def registration_open() -> bool:
    return env_on("CLK_ALLOW_REGISTRATION", "1")


def reset_allowed() -> bool:
    return env_on("CLK_ALLOW_RESET", "1")


def today() -> date:
    """The business date. Set CLK_TZ (for example America/Toronto) so the server's
    own timezone does not decide when a shipment becomes late."""
    tz = os.environ.get("CLK_TZ")
    return datetime.now(ZoneInfo(tz)).date() if tz else date.today()


def client_ip(request: Request) -> str:
    if env_on("CLK_TRUST_PROXY", "0"):
        fwd = request.headers.get("x-forwarded-for", "")
        if fwd.strip():
            return fwd.split(",")[-1].strip()[:64]   # rightmost: the one our proxy appended
    return request.client.host if request.client else "unknown"


def secure_cookie(request: Request) -> bool:
    setting = os.environ.get("CLK_COOKIE_SECURE")
    if setting in ("1", "0"):
        return setting == "1"
    proto = request.url.scheme
    if env_on("CLK_TRUST_PROXY", "0"):
        proto = request.headers.get("x-forwarded-proto", proto)
    return proto == "https"


# ---------- in-memory rate limiting ----------
class Limiter:
    """Sliding-window failure counters, kept in memory (per process, reset on restart).
    The number of keys is capped so random usernames cannot grow it without limit."""

    def __init__(self, max_keys: int = 10_000, max_window: int = 3600):
        self.hits: dict[str, list[float]] = {}
        self.max_keys, self.max_window = max_keys, max_window

    def recent(self, key: str, window: float) -> int:
        now = time.time()
        kept = [t for t in self.hits.get(key, []) if now - t < window]
        if kept:
            self.hits[key] = kept
        else:
            self.hits.pop(key, None)
        return len(kept)

    def locked(self, key: str, limit: int, window: float) -> bool:
        return self.recent(key, window) >= limit

    def hit(self, key: str) -> None:
        if key not in self.hits and len(self.hits) >= self.max_keys:
            self._prune()
        self.hits.setdefault(key, []).append(time.time())

    def clear(self, key: str | None = None) -> None:
        if key is None:
            self.hits.clear()
        else:
            self.hits.pop(key, None)

    def _prune(self) -> None:
        cutoff = time.time() - self.max_window
        for k in [k for k, v in self.hits.items() if not v or v[-1] < cutoff]:
            del self.hits[k]
        if len(self.hits) >= self.max_keys:           # still full: drop the oldest quarter
            for k in sorted(self.hits, key=lambda k: self.hits[k][-1])[: self.max_keys // 4]:
                del self.hits[k]


FAILS = Limiter()


# ---------- app, security headers, error shapes ----------
def csrf(request: Request):
    """Block cross-site writes. Browsers cannot add this header to a cross-site form,
    and a cross-origin fetch carrying it needs a CORS preflight that we never grant.
    As a second layer, a request that names an Origin must come from our own host."""
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return
    if request.headers.get("x-requested-with") != "XMLHttpRequest":
        raise HTTPException(403, "Missing X-Requested-With header.")
    origin = request.headers.get("origin")
    if origin is not None:
        extra = {h.strip().lower() for h in os.environ.get("CLK_ALLOWED_ORIGINS", "").split(",") if h.strip()}
        allowed = {request.headers.get("host", "").lower()} | extra
        host = urlparse(origin).netloc.lower()
        if not host or host not in allowed:
            raise HTTPException(403, "Cross-origin request blocked.")


@asynccontextmanager
async def lifespan(_app):
    today()          # fails at startup, not on the first request, if CLK_TZ is not a real timezone
    init_db()
    yield


_docs = os.environ.get("CLK_DOCS") == "1"      # API docs are off unless asked for
app = FastAPI(title="Freight Exceptions Desk", dependencies=[Depends(csrf)], lifespan=lifespan,
              docs_url="/docs" if _docs else None, redoc_url=None,
              openapi_url="/openapi.json" if _docs else None)

CSP = ("default-src 'self'; script-src 'self'; style-src 'self' https://fonts.googleapis.com; "
       "font-src https://fonts.gstatic.com; img-src 'self' data:; connect-src 'self'; "
       "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
HEADERS = {"Content-Security-Policy": CSP, "X-Content-Type-Options": "nosniff",
           "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer",
           "Permissions-Policy": "geolocation=(), camera=(), microphone=()"}


@app.middleware("http")
async def guard(request: Request, call_next):
    length = request.headers.get("content-length", "")
    if length.isdigit() and int(length) > MAX_BODY:
        response = JSONResponse({"detail": "Request body too large."}, status_code=413)
    else:
        response = await call_next(request)
    for k, v in HEADERS.items():
        response.headers.setdefault(k, v)
    if request.url.path.startswith("/api/") or request.url.path == "/healthz":
        response.headers["Cache-Control"] = "no-store"
    proto = request.url.scheme
    if env_on("CLK_TRUST_PROXY", "0"):
        proto = request.headers.get("x-forwarded-proto", proto)
    if proto == "https":
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return response


@app.exception_handler(RequestValidationError)
async def validation_error(_request: Request, exc: RequestValidationError):
    """One error shape for every 422: {"detail": {"errors": {field: message}}}."""
    errors: dict[str, str] = {}
    for e in exc.errors():
        name = next((str(p) for p in reversed(e["loc"]) if isinstance(p, str) and p != "body"), "body")
        errors.setdefault(name, "Required." if e["type"] == "missing" else "Invalid value.")
    return JSONResponse({"detail": {"errors": errors}}, status_code=422)


# ---------- database ----------
def db_path() -> str:
    return os.environ.get("CLK_DB", "exceptions.db")


@contextmanager
def db():
    conn = sqlite3.connect(db_path(), timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def migrate(conn: sqlite3.Connection) -> None:
    """Versioned schema changes tracked in PRAGMA user_version. Databases made by
    earlier versions of this app (version 0 with tables already present) upgrade in place."""
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > 2:
        raise RuntimeError("This database was made by a newer version of the app.")
    if version < 1:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS shipments (
                ref TEXT PRIMARY KEY, service TEXT NOT NULL, origin TEXT NOT NULL,
                destination TEXT NOT NULL, customer TEXT NOT NULL,
                pickup TEXT NOT NULL, eta TEXT NOT NULL, status TEXT NOT NULL,
                pod INTEGER NOT NULL DEFAULT 0)""")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE NOT NULL,
                pw_hash TEXT NOT NULL, role TEXT NOT NULL, created TEXT NOT NULL)""")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS sessions (
                token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL, expires REAL NOT NULL)""")
        conn.execute("PRAGMA user_version = 1")
    if version < 2:
        if "active" not in {r[1] for r in conn.execute("PRAGMA table_info(users)")}:
            conn.execute("ALTER TABLE users ADD COLUMN active INTEGER NOT NULL DEFAULT 1")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT, ref TEXT NOT NULL, at TEXT NOT NULL,
                actor TEXT NOT NULL, action TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '')""")
        conn.execute("CREATE INDEX IF NOT EXISTS events_ref ON events(ref)")
        conn.execute("CREATE INDEX IF NOT EXISTS sessions_user ON sessions(user_id)")
        conn.execute("PRAGMA user_version = 2")


def seed(conn: sqlite3.Connection) -> None:
    t = today()
    conn.executemany(
        "INSERT INTO shipments(ref,service,origin,destination,customer,pickup,eta,status,pod) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        [(r, s, o, d, c, (t + timedelta(days=p)).isoformat(), (t + timedelta(days=e)).isoformat(), st, pod)
         for r, s, o, d, c, p, e, st, pod in SEED])


def init_db(reset: bool = False) -> None:
    with db() as conn:
        migrate(conn)
        if reset:       # one transaction: readers never see a missing table
            conn.execute("DELETE FROM events")
            conn.execute("DELETE FROM shipments")
            seed(conn)
        elif env_on("CLK_SEED", "1") and conn.execute("SELECT COUNT(*) FROM shipments").fetchone()[0] == 0:
            seed(conn)


def record(conn: sqlite3.Connection, ref: str, actor: str, action: str, detail: str = "") -> None:
    conn.execute("INSERT INTO events(ref, at, actor, action, detail) VALUES (?,?,?,?,?)",
                 (ref, datetime.now(timezone.utc).isoformat(timespec="seconds"), actor, action, detail))


# ---------- business rules ----------
def flags(row: sqlite3.Row, on: date) -> list[dict]:
    """Exception rules. Kept in one place so they are easy to test and change."""
    status = row["status"]
    if status == "Cancelled":
        return []
    eta_days = (date.fromisoformat(row["eta"]) - on).days
    pickup_days = (date.fromisoformat(row["pickup"]) - on).days
    out = []
    if status != "Delivered" and eta_days < 0:
        out.append({"label": f"Late {-eta_days} d", "kind": "late", "code": "late"})
    if status == "Delivered" and not row["pod"]:
        out.append({"label": "No POD", "kind": "warn", "code": "no_pod"})
    if status == "Booked" and pickup_days < 0:
        out.append({"label": f"Pickup overdue {-pickup_days} d", "kind": "late", "code": "at_risk"})
    elif status == "Booked" and pickup_days <= PICKUP_RISK_DAYS:
        out.append({"label": "Pickup at risk", "kind": "warn", "code": "at_risk"})
    return out


def serialize(row: sqlite3.Row, on: date) -> dict:
    d = {k: row[k] for k in ("ref", "service", "origin", "destination", "customer",
                            "pickup", "eta", "status")}
    d["pod"] = bool(row["pod"])
    d["flags"] = flags(row, on)
    return d


def apply_action(status: str, pod: int, action: str):
    """The workflow. Returns the new (status, pod), or None if the move is not allowed."""
    if action == "pick" and status == "Booked":
        return "In transit", pod
    if action == "done" and status in IN_FLIGHT:
        return "Delivered", pod
    if action == "pod" and status == "Delivered" and not pod:
        return status, 1
    if action == "cancel" and status == "Booked":
        return "Cancelled", pod
    return None


def summarize(items: list[dict]) -> dict:
    summary = {"active": 0, "late": 0, "no_pod": 0, "at_risk": 0}
    for s in items:
        if s["status"] == "Cancelled":
            continue
        summary["active"] += s["status"] != "Delivered"
        for f in s["flags"]:
            summary[f["code"]] += 1
    return summary


class NewShipment(BaseModel):
    reference: str
    service: str
    origin: str
    destination: str
    pickup: str
    eta: str
    customer: str = ""


def parse_date(text: str) -> date | None:
    """Strict YYYY-MM-DD only (fromisoformat alone also accepts 20300101 and week dates)."""
    text = text.strip()
    if not DATE_RE.fullmatch(text):
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def has_control(text: str) -> bool:
    return any(unicodedata.category(ch).startswith("C") for ch in text)


def check_place(value: str, what: str, errors: dict, key: str) -> None:
    value = value.strip()
    if not value:
        errors[key] = f"Enter {what}."
    elif len(value) > MAX_PLACE:
        errors[key] = f"Keep it under {MAX_PLACE + 1} characters."
    elif has_control(value):
        errors[key] = "Remove special control characters."


def check_eta(pickup: date, eta: date | None, errors: dict) -> None:
    if eta is None:
        return
    if eta <= pickup:
        errors["eta"] = "ETA must be after pickup."
    elif (eta - pickup).days > MAX_TRANSIT_DAYS:
        errors["eta"] = f"ETA is more than {MAX_TRANSIT_DAYS} days after pickup."


def validate(p: NewShipment, existing: set[str]) -> dict[str, str]:
    errors: dict[str, str] = {}
    ref = p.reference.strip()
    if not REF_RE.fullmatch(ref):
        errors["reference"] = "Use the format CLK-12345."
    elif ref in existing:
        errors["reference"] = "This reference already exists."
    if p.service not in SERVICES:
        errors["service"] = "Choose LTL, Truckload or Intermodal."
    check_place(p.origin, "an origin", errors, "origin")
    check_place(p.destination, "a destination", errors, "destination")
    if "destination" not in errors and "origin" not in errors \
            and p.origin.strip().lower() == p.destination.strip().lower():
        errors["destination"] = "Destination must differ from origin."
    if p.customer.strip():
        check_place(p.customer, "a customer", errors, "customer")
    pickup, eta = parse_date(p.pickup), parse_date(p.eta)
    if pickup is None:
        errors["pickup"] = "Choose a pickup date."
    elif pickup < today():
        errors["pickup"] = "Pickup can't be in the past."
    if eta is None:
        errors["eta"] = "Choose an ETA."
    if pickup:
        check_eta(pickup, eta, errors)
    return errors


# ---------- authentication ----------
def hash_password(pw: str) -> str:
    salt = secrets.token_bytes(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=SCRYPT_N, r=8, p=1, dklen=32)
    return f"scrypt${SCRYPT_N}${salt.hex()}${h.hex()}"


def verify_password(pw: str, stored: str) -> bool:
    try:
        _, n, salt, h = stored.split("$")
        calc = hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt), n=int(n), r=8, p=1, dklen=32)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(calc.hex(), h)


DUMMY_HASH = hash_password("dummy-password-for-timing")  # equalises time for unknown users


def sha(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def check_username(u: str) -> dict[str, str]:
    if not USER_RE.fullmatch(u):
        return {"username": "Use 3 to 30 letters, numbers, dots, dashes or underscores."}
    return {}


def check_password(pw: str, username: str) -> dict[str, str]:
    if len(pw) < 10:
        return {"password": "Use at least 10 characters."}
    if len(pw) > 128:
        return {"password": "Use at most 128 characters."}
    if username and username in pw.lower():
        return {"password": "Password must not contain your username."}
    if pw.lower() in COMMON:
        return {"password": "That password is too common."}
    if not pw.strip() or len(set(pw)) < 5:
        return {"password": "Use a more varied password."}
    return {}


def new_session(conn: sqlite3.Connection, user_id: int) -> str:
    token = secrets.token_urlsafe(32)   # only its SHA-256 is stored
    conn.execute("DELETE FROM sessions WHERE expires < ?", (time.time(),))
    conn.execute(            # keep the newest sessions only, so one account cannot pile up tokens
        "DELETE FROM sessions WHERE user_id=? AND token_hash NOT IN "
        "(SELECT token_hash FROM sessions WHERE user_id=? ORDER BY expires DESC LIMIT ?)",
        (user_id, user_id, MAX_SESSIONS_PER_USER - 1))
    conn.execute("INSERT INTO sessions VALUES (?,?,?)",
                 (sha(token), user_id, time.time() + SESSION_HOURS * 3600))
    return token


def set_cookie(request: Request, response: Response, token: str) -> None:
    response.set_cookie(COOKIE, token, max_age=SESSION_HOURS * 3600, httponly=True,
                        samesite="lax", secure=secure_cookie(request), path="/")


def current_user(request: Request) -> dict:
    token = request.cookies.get(COOKIE)
    if not token:
        raise HTTPException(401, "Sign in to continue.")
    with db() as conn:
        row = conn.execute(
            "SELECT u.id, u.username, u.role, u.active, s.expires FROM sessions s "
            "JOIN users u ON u.id = s.user_id WHERE s.token_hash = ?", (sha(token),)).fetchone()
        if row is not None and (row["expires"] < time.time() or not row["active"]):
            conn.execute("DELETE FROM sessions WHERE token_hash = ?", (sha(token),))
            conn.commit()
            row = None
    if row is None:
        raise HTTPException(401, "Your session has expired. Sign in again.")
    return {"id": row["id"], "username": row["username"], "role": row["role"]}


def require_admin(user: dict = Depends(current_user)) -> dict:
    if user["role"] != "admin":
        raise HTTPException(403, "Admin access required.")
    return user


class Credentials(BaseModel):
    username: str
    password: str


class PasswordChange(BaseModel):
    current_password: str
    new_password: str


@app.get("/healthz")
def healthz():
    with db() as conn:
        conn.execute("SELECT 1").fetchone()
    return {"ok": True}


@app.get("/api/config")
def config():
    return {"registration": registration_open(), "reset": reset_allowed(), "services": list(SERVICES)}


@app.post("/api/auth/register", status_code=201)
def register(c: Credentials, request: Request, response: Response):
    ip = client_ip(request)
    if FAILS.locked(f"register:{ip}", REGISTER_LIMIT, REGISTER_WINDOW):
        raise HTTPException(429, "Too many sign-ups from this address. Try again later.")
    FAILS.hit(f"register:{ip}")
    if not registration_open():
        raise HTTPException(403, "Sign-up is closed. Ask an administrator for an account.")
    username = c.username.strip().lower()
    errors = {**check_username(username), **check_password(c.password, username)}
    if errors:
        raise HTTPException(422, detail={"errors": errors})
    admins = {a.strip().lower() for a in os.environ.get("CLK_ADMINS", "").split(",") if a.strip()}
    role = "admin" if username in admins else "dispatcher"
    pw_hash = hash_password(c.password)
    with db() as conn:
        try:
            cur = conn.execute("INSERT INTO users(username, pw_hash, role, created) VALUES (?,?,?,?)",
                               (username, pw_hash, role, today().isoformat()))
        except sqlite3.IntegrityError:
            raise HTTPException(409, detail={"errors": {"username": "That username is taken."}})
        token = new_session(conn, cur.lastrowid)
    set_cookie(request, response, token)
    return {"username": username, "role": role}


@app.post("/api/auth/login")
def login(c: Credentials, request: Request, response: Response):
    username = c.username.strip().lower()
    ip = client_ip(request)
    keys = (f"login:{username[:64]}:{ip}", f"login-ip:{ip}", f"login-user:{username[:64]}")
    limits = (MAX_FAILS, IP_MAX_FAILS, USER_MAX_FAILS)
    if any(FAILS.locked(k, n, LOCK_SECONDS) for k, n in zip(keys, limits)):
        raise HTTPException(429, "Too many failed attempts. Try again in a few minutes.")
    with db() as conn:
        row = conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
        too_long = len(c.password) > 128
        ok = verify_password("x" if too_long else c.password, row["pw_hash"] if row else DUMMY_HASH)
        if not (row and ok and not too_long and row["active"]):
            for k in keys:
                FAILS.hit(k)
            log.warning("failed login for %r from %s", username[:64], ip)
            raise HTTPException(401, "Invalid username or password.")
        FAILS.clear(keys[0])
        FAILS.clear(keys[2])
        token = new_session(conn, row["id"])
    set_cookie(request, response, token)
    return {"username": row["username"], "role": row["role"]}


@app.post("/api/auth/logout")
def logout(request: Request, response: Response):
    token = request.cookies.get(COOKIE)
    if token:
        with db() as conn:
            conn.execute("DELETE FROM sessions WHERE token_hash = ?", (sha(token),))
    response.delete_cookie(COOKIE, path="/")
    return {"ok": True}


@app.post("/api/auth/logout-all")
def logout_all(response: Response, user: dict = Depends(current_user)):
    with db() as conn:
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (user["id"],))
    response.delete_cookie(COOKIE, path="/")
    return {"ok": True}


@app.post("/api/auth/password")
def change_password(body: PasswordChange, request: Request, response: Response,
                    user: dict = Depends(current_user)):
    """Needs the current password. Ends every other session, so a stolen cookie stops working."""
    key = f"password:{user['id']}"
    if FAILS.locked(key, MAX_FAILS, LOCK_SECONDS):
        raise HTTPException(429, "Too many failed attempts. Try again in a few minutes.")
    with db() as conn:
        row = conn.execute("SELECT pw_hash FROM users WHERE id = ?", (user["id"],)).fetchone()
        if len(body.current_password) > 128 or not verify_password(body.current_password, row["pw_hash"]):
            FAILS.hit(key)
            raise HTTPException(401, "Current password is incorrect.")
        errors = check_password(body.new_password, user["username"])
        if not errors and body.new_password == body.current_password:
            errors = {"password": "Choose a password you have not used before."}
        if errors:
            raise HTTPException(422, detail={"errors": {"new_password": errors["password"]}})
        conn.execute("UPDATE users SET pw_hash = ? WHERE id = ?", (hash_password(body.new_password), user["id"]))
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (user["id"],))
        token = new_session(conn, user["id"])
    FAILS.clear(key)
    set_cookie(request, response, token)
    return {"ok": True}


@app.get("/api/auth/me")
def me(user: dict = Depends(current_user)):
    return {"username": user["username"], "role": user["role"]}


# ---------- shipments ----------
Service = Literal["All", "LTL", "Truckload", "Intermodal"]
SORTS = {
    "eta": lambda s: (s["eta"], s["ref"]),
    "flags": lambda s: (-len(s["flags"]), s["eta"], s["ref"]),
    "ref": lambda s: s["ref"],
}


def query_items(svc: str, exceptions: bool, q: str, sort: str, include_cancelled: bool):
    on = today()
    with db() as conn:
        rows = conn.execute("SELECT * FROM shipments").fetchall()
    everything = [serialize(r, on) for r in rows]
    needle = q.strip().lower()
    items = [
        s for s in everything
        if (svc == "All" or s["service"] == svc)
        and (include_cancelled or s["status"] != "Cancelled")
        and (not exceptions or s["flags"])
        and (not needle or needle in " ".join(
            [s["ref"], s["customer"], s["origin"], s["destination"]]).lower())
    ]
    items.sort(key=SORTS[sort])
    return items, summarize(everything)


@app.get("/api/shipments")
def list_shipments(
    svc: Service = "All",
    exceptions: bool = False,
    q: str = Query("", max_length=100),
    sort: Literal["eta", "flags", "ref"] = "eta",
    include_cancelled: bool = False,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    user: dict = Depends(current_user),
):
    items, summary = query_items(svc, exceptions, q, sort, include_cancelled)
    return {"shipments": items[offset: offset + limit], "total": len(items), "summary": summary}


def csv_safe(value) -> str:
    """Stop spreadsheet formula injection: a cell starting with = + - @ is read as a formula."""
    text = str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


@app.get("/api/shipments.csv")
def export_csv(
    svc: Service = "All",
    exceptions: bool = False,
    q: str = Query("", max_length=100),
    sort: Literal["eta", "flags", "ref"] = "eta",
    include_cancelled: bool = False,
    user: dict = Depends(current_user),
):
    items, _ = query_items(svc, exceptions, q, sort, include_cancelled)
    buf = io.StringIO()
    out = csv.writer(buf)
    out.writerow(["reference", "service", "origin", "destination", "customer", "pickup", "eta",
                  "status", "pod_received", "flags"])
    for s in items:
        out.writerow([csv_safe(v) for v in (
            s["ref"], s["service"], s["origin"], s["destination"], s["customer"], s["pickup"],
            s["eta"], s["status"], "yes" if s["pod"] else "no", "; ".join(f["label"] for f in s["flags"]))])
    return Response(buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="shipments-{today().isoformat()}.csv"'})


def get_row(conn: sqlite3.Connection, ref: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM shipments WHERE ref=?", (ref,)).fetchone() \
        if REF_RE.fullmatch(ref) else None
    if row is None:
        raise HTTPException(404, "Shipment not found.")
    return row


@app.get("/api/shipments/{ref}")
def shipment_detail(ref: str, user: dict = Depends(current_user)):
    with db() as conn:
        row = get_row(conn, ref)
        history = conn.execute(
            "SELECT at, actor, action, detail FROM events WHERE ref=? ORDER BY id DESC LIMIT 50", (ref,)).fetchall()
    return {**serialize(row, today()), "history": [dict(h) for h in history]}


@app.post("/api/shipments", status_code=201)
def create_shipment(p: NewShipment, user: dict = Depends(current_user)):
    ref = p.reference.strip()
    with db() as conn:
        existing = {r[0] for r in conn.execute("SELECT ref FROM shipments WHERE ref=?", (ref,))}
        errors = validate(p, existing)
        if errors:
            raise HTTPException(status_code=422, detail={"errors": errors})
        try:
            conn.execute(
                "INSERT INTO shipments(ref,service,origin,destination,customer,pickup,eta,status,pod) "
                "VALUES (?,?,?,?,?,?,?,?,0)",
                (ref, p.service, p.origin.strip(), p.destination.strip(), p.customer.strip() or "New customer",
                 parse_date(p.pickup).isoformat(), parse_date(p.eta).isoformat(), "Booked"))
        except sqlite3.IntegrityError:       # two people created the same reference at once
            raise HTTPException(422, detail={"errors": {"reference": "This reference already exists."}})
        record(conn, ref, user["username"], "created", f"{p.origin.strip()} to {p.destination.strip()}")
        row = get_row(conn, ref)
    return serialize(row, today())


class Action(BaseModel):
    action: Literal["pick", "done", "pod", "cancel"]


@app.post("/api/shipments/{ref}/action")
def shipment_action(ref: str, body: Action, user: dict = Depends(current_user)):
    with db() as conn:
        row = get_row(conn, ref)
        new = apply_action(row["status"], row["pod"], body.action)
        if new is None:
            raise HTTPException(409, f"Cannot apply '{body.action}' to a shipment that is {row['status'].lower()}.")
        # the WHERE clause makes a double click or two dispatchers at once apply only once
        done = conn.execute("UPDATE shipments SET status=?, pod=? WHERE ref=? AND status=? AND pod=?",
                            (new[0], new[1], ref, row["status"], row["pod"]))
        if done.rowcount != 1:
            raise HTTPException(409, "This shipment was just changed by someone else. Reload and try again.")
        record(conn, ref, user["username"], body.action, f"{row['status']} to {new[0]}" if new[0] != row["status"] else "")
        row = get_row(conn, ref)
    return serialize(row, today())


class EtaChange(BaseModel):
    eta: str


@app.patch("/api/shipments/{ref}")
def revise_eta(ref: str, body: EtaChange, user: dict = Depends(current_user)):
    with db() as conn:
        row = get_row(conn, ref)
        if row["status"] in CLOSED:
            raise HTTPException(409, f"Cannot change the ETA of a shipment that is {row['status'].lower()}.")
        eta = parse_date(body.eta)
        errors: dict[str, str] = {}
        if eta is None:
            errors["eta"] = "Choose an ETA."
        else:
            check_eta(date.fromisoformat(row["pickup"]), eta, errors)
            if not errors and eta < today():
                errors["eta"] = "ETA can't be in the past."
        if errors:
            raise HTTPException(422, detail={"errors": errors})
        conn.execute("UPDATE shipments SET eta=? WHERE ref=?", (eta.isoformat(), ref))
        record(conn, ref, user["username"], "eta", f"{row['eta']} to {eta.isoformat()}")
        row = get_row(conn, ref)
    return serialize(row, today())


@app.post("/api/reset")
def reset(user: dict = Depends(require_admin)):
    if not reset_allowed():
        raise HTTPException(403, "Resetting data is turned off on this server.")
    init_db(reset=True)
    log.warning("sample data reset by %r", user["username"])
    return {"ok": True}


app.mount("/", StaticFiles(directory=Path(__file__).parent / "static", html=True), name="static")
