#!/usr/bin/env python3
"""Act as a named test user on the local Grist and Metabase (docker compose stack, GRIST_TEST_LOGIN=1).

A user "alice" is alice@example.com in both applications, as with a shared directory.

    lab.py adduser alice [editors|viewers|members|owners|none]   create the user in both, with a Grist team role
    lab.py users                                                  list the test users
    lab.py grist alice GET  /api/orgs/current/workspaces
    lab.py grist alice POST /api/workspaces/3/docs '{"name": "Budget"}'
    lab.py mb    alice GET  /api/database
    lab.py mb    alice POST /api/dataset '{"database": 5, "type": "native", "native": {"query": "select 1"}}'
    lab.py seed alice "Ventes 2026"                               a demo document (3 linked tables, all column types)
    lab.py sync-status                                            what the sync service last did

Each call prints the HTTP status, then the response (JSON, cut at --max characters, default 6000).
"admin" is the Grist team owner and the Metabase administrator.
"""
import http.cookiejar
import json
import os
import sys
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
STATE = os.path.join(HERE, ".lab")
E = os.environ
GRIST = E.get("GRIST_URL", "http://localhost:8484").rstrip("/")
MB = E.get("METABASE_URL", "http://localhost:3000").rstrip("/")
TEAM = E.get("GRIST_TEAM", "equipe")
SYNC = E.get("SYNC_STATUS_URL", "http://localhost:8085/status")
ADMIN_EMAIL = E.get("GRIST_DEFAULT_EMAIL", "admin@example.com")
ADMIN_PASSWORD = E.get("METABASE_ADMIN_PASSWORD", "Metabase-Demo-2026!")


def dotenv():
    env = {}
    path = os.path.join(ROOT, ".env")
    if os.path.exists(path):
        for line in open(path).read().splitlines():
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                env[k] = v
    return env


def email(name):
    return ADMIN_EMAIL if name == "admin" else f"{name}@example.com"


def password(name):
    return ADMIN_PASSWORD if name == "admin" else f"Lab-{name}-2026!"


def request(opener, method, url, body=None, headers=None):
    """(status, decoded body)"""
    data = body if isinstance(body, (bytes, type(None))) else json.dumps(body).encode()
    req = urllib.request.Request(url, method=method, data=data, headers={
        "Content-Type": "application/json", "X-Requested-With": "XMLHttpRequest", **(headers or {})})
    try:
        with opener.open(req, timeout=180) as resp:
            status, text = resp.status, resp.read().decode(errors="replace")
    except urllib.error.HTTPError as e:
        status, text = e.code, e.read().decode(errors="replace")
    try:
        return status, (json.loads(text) if text else None)
    except ValueError:
        return status, text


def load_users():
    path = os.path.join(STATE, "users.json")
    return json.load(open(path)) if os.path.exists(path) else {}


def save_users(users):
    os.makedirs(STATE, exist_ok=True)
    json.dump(users, open(os.path.join(STATE, "users.json"), "w"), indent=1)


def grist_opener(name):
    """A Grist session for the user, kept in a cookie file."""
    os.makedirs(STATE, exist_ok=True)
    jar = http.cookiejar.MozillaCookieJar(os.path.join(STATE, f"grist-{name}.cookies"))
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    if os.path.exists(jar.filename):
        jar.load(ignore_discard=True)
        status, profile = request(opener, "GET", f"{GRIST}/api/profile/user")
        if status == 200 and isinstance(profile, dict) and profile.get("email") == email(name):
            return opener
    request(opener, "GET", f"{GRIST}/test/login?username={urllib.request.quote(email(name))}")
    jar.save(ignore_discard=True)
    return opener


def grist(name, method, path, body=None):
    return request(grist_opener(name), method, GRIST + path, body)


def mb_session(name):
    os.makedirs(STATE, exist_ok=True)
    path = os.path.join(STATE, f"mb-{name}.session")
    anon = urllib.request.build_opener()
    if os.path.exists(path):
        session = open(path).read().strip()
        status, _ = request(anon, "GET", f"{MB}/api/user/current", headers={"X-Metabase-Session": session})
        if status == 200:
            return session
    status, r = request(anon, "POST", f"{MB}/api/session", {"username": email(name), "password": password(name)})
    if status != 200:
        raise SystemExit(f"Metabase login failed for {email(name)}: {status} {r}")
    open(path, "w").write(r["id"])
    return r["id"]


def mb(name, method, path, body=None):
    return request(urllib.request.build_opener(), method, MB + path, body, {"X-Metabase-Session": mb_session(name)})


def mb_admin(method, path, body=None):
    """With the sync service's API key (Administrators)."""
    return request(urllib.request.build_opener(), method, MB + path, body, {"x-api-key": dotenv()["METABASE_API_KEY"]})


def adduser(name, role="editors"):
    grist_opener(name)  # first login creates the Grist account
    status, r = grist("admin", "PATCH", f"/api/orgs/{TEAM}/access",
                      {"delta": {"users": {email(name): None if role == "none" else role}}})
    if status != 200:
        raise SystemExit(f"Grist team role not set: {status} {r}")
    status, r = mb_admin("POST", "/api/user", {"first_name": name.capitalize(), "last_name": "Lab",
                                              "email": email(name), "password": password(name)})
    if status != 200 and "already" not in json.dumps(r):
        raise SystemExit(f"Metabase user not created: {status} {r}")
    users = load_users()
    users[name] = {"email": email(name), "team_role": role}
    save_users(users)
    return users[name]


def seed(name, title):
    """Create scripts/seed_demo.py's document as the user; returns its id."""
    import subprocess
    opener = grist_opener(name)
    status, key = request(opener, "GET", f"{GRIST}/api/profile/apikey")
    if status != 200 or not key:
        status, key = request(opener, "POST", f"{GRIST}/api/profile/apikey", {})
    env = {**os.environ, "GRIST_URL": GRIST, "GRIST_API_KEY": str(key).strip('"'), "GRIST_DOC_NAME": title}
    return subprocess.check_output([sys.executable, os.path.join(ROOT, "scripts", "seed_demo.py")],
                                   env=env, text=True).strip()


def main(argv):
    limit = 6000
    if "--max" in argv:
        i = argv.index("--max")
        limit = int(argv[i + 1])
        del argv[i:i + 2]
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    cmd = argv[0]
    if cmd == "adduser":
        print(json.dumps(adduser(argv[1], argv[2] if len(argv) > 2 else "editors")))
        return 0
    if cmd == "seed":
        print(seed(argv[1], argv[2] if len(argv) > 2 else "Ventes démo"))
        return 0
    if cmd == "users":
        print(json.dumps(load_users(), indent=1))
        return 0
    if cmd == "sync-status":
        status, r = request(urllib.request.build_opener(), "GET", SYNC)
        print(status, json.dumps(r, indent=1, ensure_ascii=False))
        return 0
    if cmd in ("grist", "mb") and len(argv) >= 4:
        body = json.loads(argv[4]) if len(argv) > 4 and argv[4] else None
        status, r = (grist if cmd == "grist" else mb)(argv[1], argv[2].upper(), argv[3], body)
        text = r if isinstance(r, str) else json.dumps(r, indent=1, ensure_ascii=False)
        print(status)
        print(text[:limit] + (f"\n... ({len(text) - limit} more characters, use --max)" if len(text) > limit else ""))
        return 0 if status < 400 else 1
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
