#!/usr/bin/env python3
"""Prepare the local stack (docker compose) for grist-metabase-sync, and show the steps to do by hand elsewhere.

  1. Grist: a service account, owner of the team site, and its API key.
  2. Grist's PostgreSQL: the read-only role of sync/grist-db-role.sql.
  3. Metabase: first admin account (if none), an API key of the Administrators group, sample database removed.
  4. Writes the three secrets to .env, read by `docker compose --profile sync up -d sync`.

Needs GRIST_TEST_LOGIN=1 on Grist (test stacks only): in production the service account is created through your
login system, and its key copied from its Grist profile page.

    python3 scripts/bootstrap_demo.py
"""
import http.cookiejar
import json
import os
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
E = os.environ
GRIST = E.get("GRIST_URL", "http://localhost:8484").rstrip("/")
MB = E.get("METABASE_URL", "http://localhost:3000").rstrip("/")
TEAM = E.get("GRIST_TEAM", "equipe")
GRIST_ADMIN = E.get("GRIST_DEFAULT_EMAIL", "admin@example.com")
READER = E.get("GRIST_SERVICE_EMAIL", "metabase-service@example.com")
MB_ADMIN = E.get("METABASE_ADMIN_EMAIL", "admin@example.com")
MB_PASSWORD = E.get("METABASE_ADMIN_PASSWORD", "Metabase-Demo-2026!")


def call(opener, method, url, body=None, headers=None):
    req = urllib.request.Request(url, method=method, data=None if body is None else json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", "X-Requested-With": "XMLHttpRequest",
                                          **(headers or {})})
    try:
        with opener.open(req, timeout=120) as resp:
            text = resp.read().decode()
    except urllib.error.HTTPError as e:
        raise SystemExit(f"{method} {url} -> {e.code}: {e.read().decode()[:400]}")
    try:
        return json.loads(text) if text else None
    except ValueError:
        return text


def grist_session(email):
    """A logged-in Grist session for `email` (test login)."""
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    call(opener, "GET", f"{GRIST}/test/login?username={urllib.request.quote(email)}")
    profile = call(opener, "GET", f"{GRIST}/api/profile/user")
    if not isinstance(profile, dict) or profile.get("email") != email:
        raise SystemExit(f"Grist test login failed for {email}: is GRIST_TEST_LOGIN=1 set? ({profile})")
    return opener


def grist_api_key(opener):
    key = call(opener, "GET", f"{GRIST}/api/profile/apikey")
    if not key or not isinstance(key, str):
        key = call(opener, "POST", f"{GRIST}/api/profile/apikey", {})
    return key.strip('"')


def wait(url, name):
    for _ in range(120):
        try:
            urllib.request.urlopen(url, timeout=5).read()
            return
        except Exception:  # noqa: BLE001
            time.sleep(2)
    raise SystemExit(f"{name} does not answer at {url}")


def main():
    wait(GRIST + "/status", "Grist")
    wait(MB + "/api/health", "Metabase")

    # 1. Grist service account: an owner of the team, to download documents whose rules restrict viewers
    admin = grist_session(GRIST_ADMIN)
    orgs = call(admin, "GET", f"{GRIST}/api/orgs")
    if not any(o.get("domain") == TEAM for o in orgs):
        raise SystemExit(f"no team site {TEAM!r} in Grist: {[o.get('domain') for o in orgs]}")
    reader_key = grist_api_key(grist_session(READER))
    call(admin, "PATCH", f"{GRIST}/api/orgs/{TEAM}/access", {"delta": {"users": {READER: "owners"}}})
    print(f"Grist: {READER} is an owner of team {TEAM!r}")

    # 2. read-only PostgreSQL role
    db_pass = secrets.token_urlsafe(24)
    sql = open(os.path.join(ROOT, "sync", "grist-db-role.sql")).read()
    subprocess.run(["docker", "compose", "exec", "-T", "grist-db", "psql", "-q", "-v", "ON_ERROR_STOP=1",
                    "-U", "grist", "-d", "grist", "-v", f"role_password='{db_pass}'", "-f", "-"],
                   input=sql, text=True, check=True, cwd=ROOT)
    print("PostgreSQL: role grist_metabase_ro ready")

    # 3. Metabase admin and API key
    anon = urllib.request.build_opener()
    props = call(anon, "GET", f"{MB}/api/session/properties")
    if not props.get("has-user-setup"):
        call(anon, "POST", f"{MB}/api/setup", {
            "token": props["setup-token"],
            "user": {"email": MB_ADMIN, "first_name": "Admin", "last_name": "Demo", "password": MB_PASSWORD,
                     "site_name": "Demo"},
            "prefs": {"site_name": "Demo", "site_locale": "fr", "allow_tracking": False}})
        print(f"Metabase: admin {MB_ADMIN} created")
    session = call(anon, "POST", f"{MB}/api/session", {"username": MB_ADMIN, "password": MB_PASSWORD})["id"]
    mb = lambda m, p, b=None: call(anon, m, MB + p, b, {"X-Metabase-Session": session})  # noqa: E731
    groups = mb("GET", "/api/permissions/group")
    admin_group = next(g["id"] for g in groups
                       if g.get("magic_group_type") == "admin" or g["name"] in ("Administrators", "Administrateurs"))
    for key in mb("GET", "/api/api-key"):
        if key["name"] == "grist-metabase-sync":
            mb("DELETE", f"/api/api-key/{key['id']}")
    mb_key = mb("POST", "/api/api-key", {"name": "grist-metabase-sync", "group_id": admin_group})["unmasked_key"]
    for db in mb("GET", "/api/database")["data"]:
        if db.get("is_sample"):
            mb("DELETE", f"/api/database/{db['id']}")
    print("Metabase: API key 'grist-metabase-sync' created (Administrators)")
    # French formats (Admin > Settings > Localization): "15 décembre, 2025", 20:00, 6 781 500,5
    mb("PUT", "/api/setting/custom-formatting", {"value": {
        "type/Temporal": {"date_style": "D MMMM, YYYY", "date_abbreviate": False, "time_style": "HH:mm"},
        "type/Number": {"number_separators": ", "}}})

    # 4. .env
    path = os.path.join(ROOT, ".env")
    kept = []
    if os.path.exists(path):
        kept = [line for line in open(path).read().splitlines()
                if line.split("=", 1)[0] not in ("GRIST_SERVICE_API_KEY", "SYNC_DB_PASS", "METABASE_API_KEY")]
    with open(path, "w") as f:
        f.write("\n".join(kept + [f"GRIST_SERVICE_API_KEY={reader_key}", f"SYNC_DB_PASS={db_pass}",
                                  f"METABASE_API_KEY={mb_key}"]) + "\n")
    os.chmod(path, 0o600)
    print(f"secrets written to {path}\nnext: docker compose --profile sync up -d sync")


if __name__ == "__main__":
    sys.exit(main())
