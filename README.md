# Freight Exceptions Desk

A small internal tool for a freight carrier that moves LTL, truckload and intermodal loads. It shows which shipments need attention, lets a dispatcher move a shipment through its workflow, and validates new bookings. All data is made-up sample data.

**Stack:** Python 3.12, FastAPI, SQLite, vanilla JavaScript front end, pytest, Docker, GitHub Actions.

## What it does

- **Flags exceptions:** late deliveries, delivered loads with no proof of delivery (POD), and bookings whose pickup is due today or overdue.
- **Workflow:** mark picked up, mark delivered, record POD, cancel a booking, and revise the ETA. Invalid moves are rejected by the API (HTTP 409), and a double click or two dispatchers acting at once only applies once.
- **History:** every change is recorded with who did it and when, and shown in the shipment's detail row.
- **Validates new shipments on the server:** reference format `CLK-12345` (ASCII digits only), unique reference, origin differs from destination, plain `YYYY-MM-DD` dates, pickup not in the past, ETA after pickup and within 120 days. Errors come back per field (HTTP 422).
- **Finding things:** filter by service, exceptions only, show cancelled, search (reference, customer, city), sort by ETA, urgency or reference, page through results, and export the current view as CSV.
- **Accounts:** register, sign in, sign out, sign out everywhere, change password. Every shipment endpoint needs a signed-in user. Resetting the sample data is admin only.

## Run it

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
uvicorn app.main:app --reload      # open http://localhost:8000
pytest -q                          # run the 314 tests
```

`pytest -q` works from the project folder or from `tests/`. A `pytest.ini` puts the project root on the import path (see "Fixed in the review").

With Docker (runs as a non-root user, has a health check, data lives in the `clk-data` volume):

```bash
docker build -t exceptions-desk .
docker run -p 8000:8000 -v clk-data:/data \
  -e CLK_ALLOW_REGISTRATION=0 -e CLK_ALLOW_RESET=0 -e CLK_SEED=0 -e CLK_TZ=America/Toronto \
  --name desk exceptions-desk
docker exec -it desk python -m app.manage create-user boss --admin
```

## Settings

All settings are environment variables.

| Variable | Default | Meaning |
| --- | --- | --- |
| `CLK_DB` | `exceptions.db` | Database file path |
| `CLK_ADMINS` | empty | Comma separated usernames that become admins **when they register** |
| `CLK_ALLOW_REGISTRATION` | `1` | Set `0` to close public sign-up; create accounts with `python -m app.manage` |
| `CLK_ALLOW_RESET` | `1` | Set `0` to disable "Reset demo data" for everyone, admins included |
| `CLK_SEED` | `1` | Set `0` to start with an empty database instead of the sample shipments |
| `CLK_TZ` | server timezone | Business timezone (for example `America/Toronto`). Decides what "today" and "late" mean |
| `CLK_COOKIE_SECURE` | automatic | The session cookie is `Secure` over HTTPS. `1` or `0` forces it |
| `CLK_TRUST_PROXY` | `0` | `1` when behind a reverse proxy that sets `X-Forwarded-For` and `X-Forwarded-Proto`. Only then are they believed |
| `CLK_ALLOWED_ORIGINS` | empty | Extra host names allowed in the `Origin` header (only needed if your proxy changes the `Host` header) |
| `CLK_DOCS` | off | `1` turns on the `/docs` API pages. Off by default |

## Accounts and security

- **Passwords** are hashed with scrypt and a random salt (Python standard library). They are never stored or returned. Rules: 10 to 128 characters, not blank, at least 5 different characters, must not contain the username, not on a list of common passwords.
- **Sessions** use a random token in an `HttpOnly`, `SameSite=Lax` cookie (`Secure` over HTTPS). Only the SHA-256 of the token is stored. They expire after 8 hours, each login issues a new token, an account keeps at most 10 live sessions, and changing a password or "sign out everywhere" ends all other sessions. A blocked account's sessions stop working at once.
- **Login errors** are identical for a wrong password, an unknown user and a blocked account, and the unknown-user path does the same hashing work, so neither the message nor the timing reveals which usernames exist.
- **Brute force limits** (HTTP 429): 5 failures per username from one address locks that pair for 5 minutes, even with the right password; 30 failures from one address stops username spraying; 25 failures against one username from any addresses stops distributed guessing. Sign-ups are limited to 20 per 10 minutes per address and password changes to 5 wrong guesses. The counters live in memory with a size cap, so they reset on restart and are per process.
- **CSRF:** every non-GET request must send `X-Requested-With: XMLHttpRequest` (browsers do not let cross-site forms add it, and a cross-origin script needs a CORS preflight that is never granted). A request that carries an `Origin` header must also come from this site's own host.
- **Browser protections:** a Content-Security-Policy that allows only this site's own scripts and styles (the page has no inline script, style or event handler), plus `X-Frame-Options`, `nosniff`, `Referrer-Policy`, `Cache-Control: no-store` on API responses, and HSTS over HTTPS. All shipment text is HTML-escaped before it is shown.
- **Input limits:** request bodies over 32 KB are refused, search text is limited to 100 characters, page size to 500, and control characters are rejected in names. All SQL uses parameters. CSV export neutralises cells that start with `=`, `+`, `-` or `@` so a spreadsheet will not run them as formulas.
- **Roles:** `dispatcher` (default) and `admin`. The admin command line (`python -m app.manage`) can create users, change roles, reset passwords, and block or unblock accounts. It refuses to demote or block the last active admin.
- **Using it for real:** close sign-up (`CLK_ALLOW_REGISTRATION=0`) and create people with the command line. With sign-up open, anyone who can reach the page can create an account and see every shipment, and whoever registers a name listed in `CLK_ADMINS` first becomes that admin.

## API

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/healthz` | Liveness check (no sign-in) |
| GET | `/api/config` | Whether sign-up and reset are on (no sign-in) |
| POST | `/api/auth/register`, `/login`, `/logout`, `/logout-all` | Create an account, sign in, sign out, sign out everywhere |
| POST | `/api/auth/password` | Change password (needs the current one) |
| GET | `/api/auth/me` | Current user |
| GET | `/api/shipments?svc=&exceptions=&q=&sort=&include_cancelled=&limit=&offset=` | List with flags, `total` and a summary |
| GET | `/api/shipments.csv?...` | The same filtered list as a CSV download |
| GET | `/api/shipments/{ref}` | One shipment with its history |
| POST | `/api/shipments` | Create a shipment (validated; `customer` is optional) |
| POST | `/api/shipments/{ref}/action` | `pick`, `done`, `pod` or `cancel` |
| PATCH | `/api/shipments/{ref}` | Revise the ETA |
| POST | `/api/reset` | Restore the sample data (admin only, can be turned off) |

Every error body looks like `{"detail": "message"}` or `{"detail": {"errors": {"field": "message"}}}`.

## Fixed in the review

| Problem | Fix |
| --- | --- |
| `pytest -q` (the command in this README and in CI) failed with `No module named 'app'`; only `python -m pytest` worked, so CI would have gone red on the first push | `pytest.ini` sets `pythonpath = .`. `tests/test_packaging.py` runs the real `pytest` command in a clean environment, and was checked to fail without the fix |
| "Pickup at risk" looked at the ETA, so a booking with a pickup days away was flagged and one with a missed pickup was not | The rule now uses the pickup date: due today is "at risk", earlier is "overdue" |
| Reference check used `\d`, which also matches non-ASCII digits | ASCII-only, whole-string match |
| `fromisoformat` accepts `20300101` and week dates, which were stored as typed and then sorted wrongly | Strict `YYYY-MM-DD`, always stored in that form |
| Two people creating the same reference at once gave a server error | Returns the normal 422 for the reference field |
| Reset dropped the table, so another request could hit a missing table | Reset runs in one transaction |
| Failed-login counters grew without limit and could lock a user out from anywhere | Bounded counters and the three limits above |
| Blank or repetitive passwords such as ten spaces were allowed | Extra password rules |
| Front end swallowed Enter and Space on buttons inside an open row, hid failed actions, could show out-of-date search results, and reset the data without asking | Fixed, with confirmation and visible error messages |
| Inline script and styles made a strict CSP impossible | Moved to `app.js` and `app.css` |
| Docker image ran as root and installed test tools | Non-root user, health check, separate `requirements-dev.txt` |
| New shipments always got the customer "New customer" | Optional customer field |

## Design notes

- The exception rules live in one function (`flags` in `app/main.py`) so a business user can change them in one place, and they are covered by tests.
- Validation happens on the server so the rules hold for any client. The page only displays the messages.
- Sample dates are generated relative to today so the demo always has late and at-risk examples.
- The database schema is versioned with `PRAGMA user_version`. A database from the first version of this app upgrades in place (tested), and a database from a newer version is refused.
- Filtering and sorting happen in Python after loading the shipments. That is fine for thousands of rows; beyond that, move them into SQL.

## Tests

314 tests, all run by `pytest -q`:

| File | Tests | Covers |
| --- | --- | --- |
| `test_scenarios.py` | 100 | Validation, filters against an independent oracle, every workflow action on every status |
| `test_auth.py` | 49 | Sign-up, login, sessions, access control, lockout, CSRF |
| `test_logic.py` | 79 | Flag rules, strict input, cancel, ETA revision, history, paging, CSV |
| `test_security.py` | 59 | Headers, origin checks, rate limits, passwords, sign-up control, admin command line |
| `test_migrations.py` | 9 | Upgrading an old database, startup, reset |
| `test_packaging.py` | 7 | How the project is run: `pytest`, requirements, Docker |
| `test_api.py` | 11 | Basic API behaviour |

The browser page itself was also exercised end to end against a running server (sign-up, filters, detail row, every action, validation messages, HTML escaping, password change). That check is not part of `pytest`.

## Not production ready

- No email verification, password reset by email, or multi-factor sign-in.
- The brute-force counters are in memory and per process, so run one worker or move them to a shared store.
- The body-size limit trusts the `Content-Length` header; put a proxy with its own limit in front.
- Sign-up reveals whether a username is taken.
- SQLite is single-server. A real deployment would use a hosted database such as SQL Server or Postgres, a migration tool such as Alembic, HTTPS, and backups.

## How AI tools were used

I used Claude (Anthropic's AI assistant) as a pair programmer, in two stages.

1. **Building the first version.** Claude helped with the scaffolding, the API and front end, and the first set of test cases and edge cases.
2. **A full review pass.** I gave Claude the finished project and asked it to fix the failing test command and cover it with a test, check the whole app for security and logic problems, add anything missing or incomplete, and bring this README up to date.

In the review pass Claude read every file, ran the test suite, and made the changes listed under "Fixed in the review" and the features described above (history, cancel, ETA revision, paging, CSV export, password change, admin command line, schema versioning, security headers and rate limits). It also wrote the tests for them.

I did not take the output on trust. Every change was run: the tests pass, the regression test for the `pytest` bug was confirmed to fail when the fix is removed, the page was driven in a simulated browser against a real server, the code was linted with pyflakes, and the dependencies were checked with `pip-audit` (no known vulnerabilities). AI output can be wrong or miss things, so the limits above are written down rather than hidden, and the decisions that matter (what the tool should do, how strict the rules are, what counts as "at risk") are mine.
