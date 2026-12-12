#!/usr/bin/env python3
"""Kubernetes bench: do once, by script, what an administrator does by hand on the real cluster.

  1. Grist: the service account logs in once (through the directory), the team owner makes it an owner of the
     team, its API key is read from its profile.
  2. Grist's PostgreSQL: the read-only role of sync/grist-db-role.sql.
  3. Metabase: first administrator (a local account), LDAP login switched on, an API key of the Administrators.
  4. The three secrets go to the Secret "metabase-grist"; the sync service is restarted.

    . tests/cluster/env.sh && python3 tests/cluster/bootstrap.py
"""
import json
import os
import secrets
import subprocess
import sys
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, os.path.dirname(HERE))
import lab  # noqa: E402

KUBECTL = os.environ.get("LAB_KUBECTL", "docker exec -i k3s kubectl -n donnees").split()
SERVICE = "svc-metabase"
MB_ADMIN = "admin@" + lab.DOMAIN


def kubectl(*args, stdin=None):
    done = subprocess.run([*KUBECTL, *args], input=stdin, text=True, capture_output=True)
    if done.returncode:
        raise SystemExit(f"kubectl {' '.join(args)}: {done.stderr[:400]}")
    return done.stdout


def main():
    # 1. Grist
    status, profile = lab.grist(SERVICE, "GET", "/api/profile/user")
    assert status == 200, profile
    status, r = lab.grist("admin", "PATCH", f"/api/orgs/{lab.TEAM}/access",
                          {"delta": {"users": {lab.email(SERVICE): "owners"}}})
    assert status == 200, r
    status, key = lab.grist(SERVICE, "GET", "/api/profile/apikey")
    if not key:
        status, key = lab.grist(SERVICE, "POST", "/api/profile/apikey", {})
    grist_key = str(key).strip('"')
    print(f"Grist: {lab.email(SERVICE)} is an owner of team {lab.TEAM!r}")

    # 2. read-only PostgreSQL role
    db_pass = secrets.token_urlsafe(24)
    kubectl("exec", "-i", "deploy/grist-db", "--", "psql", "-q", "-v", "ON_ERROR_STOP=1", "-U", "grist", "-d", "grist",
            "-v", f"role_password='{db_pass}'", "-f", "-",
            stdin=open(os.path.join(ROOT, "sync", "grist-db-role.sql")).read())
    print("PostgreSQL: role grist_metabase_ro ready")

    # 3. Metabase
    anon = urllib.request.build_opener()
    status, props = lab.request(anon, "GET", f"{lab.MB}/api/session/properties")
    if not props.get("has-user-setup"):
        status, r = lab.request(anon, "POST", f"{lab.MB}/api/setup", {
            "token": props["setup-token"],
            "user": {"email": MB_ADMIN, "first_name": "Admin", "last_name": "Metabase",
                     "password": lab.ADMIN_PASSWORD, "site_name": "Entreprise"},
            "prefs": {"site_name": "Entreprise", "site_locale": "fr", "allow_tracking": False}})
        assert status == 200, r
        print(f"Metabase: administrator {MB_ADMIN} created")
    status, r = lab.request(anon, "POST", f"{lab.MB}/api/session", {"username": MB_ADMIN, "password": lab.ADMIN_PASSWORD})
    assert status == 200, r
    session = {"X-Metabase-Session": r["id"]}
    mb = lambda m, p, b=None: lab.request(anon, m, lab.MB + p, b, session)  # noqa: E731
    status, r = mb("PUT", "/api/ldap/settings", {
        "ldap-enabled": True, "ldap-host": "openldap.annuaire.svc", "ldap-port": 389, "ldap-security": "none",
        "ldap-bind-dn": f"cn=admin,{lab.LDAP_BASE}", "ldap-password": "annuaire-admin",
        "ldap-user-base": f"ou=people,{lab.LDAP_BASE}",
        "ldap-user-filter": "(&(objectClass=inetOrgPerson)(|(uid={login})(mail={login})))",
        "ldap-attribute-email": "mail", "ldap-attribute-firstname": "givenName", "ldap-attribute-lastname": "sn"})
    assert status in (200, 204), (status, r)
    print("Metabase: LDAP login enabled")
    # French formats (Admin > Settings > Localization): "15 décembre, 2025", 20:00, 6 781 500,5
    status, r = mb("PUT", "/api/setting/custom-formatting", {"value": {
        "type/Temporal": {"date_style": "D MMMM, YYYY", "date_abbreviate": False, "time_style": "HH:mm"},
        "type/Number": {"number_separators": ", "}}})
    assert status in (200, 204), (status, r)
    status, groups = mb("GET", "/api/permissions/group")
    admins = next(g["id"] for g in groups if g.get("magic_group_type") == "admin" or g["name"].startswith("Admin"))
    for old in mb("GET", "/api/api-key")[1]:
        if old["name"] == "grist-metabase-sync":
            mb("DELETE", f"/api/api-key/{old['id']}")
    status, r = mb("POST", "/api/api-key", {"name": "grist-metabase-sync", "group_id": admins})
    assert status == 200, r
    mb_key = r["unmasked_key"]
    for db in mb("GET", "/api/database")[1]["data"]:
        if db.get("is_sample"):
            mb("DELETE", f"/api/database/{db['id']}")
    print("Metabase: API key 'grist-metabase-sync' created (Administrators)")

    # 4. secrets
    patch = {"stringData": {"grist-service-api-key": grist_key, "metabase-api-key": mb_key,
                            "grist-db-dsn": f"postgresql://grist_metabase_ro:{db_pass}@grist-db:5432/grist"}}
    kubectl("patch", "secret", "metabase-grist", "--type", "merge", "-p", json.dumps(patch))
    kubectl("rollout", "restart", "deployment/grist-metabase-sync")
    with open(os.path.join(HERE, ".secrets"), "w") as f:
        f.write(f"export METABASE_API_KEY={mb_key}\nexport GRIST_SERVICE_API_KEY={grist_key}\n")
    os.chmod(os.path.join(HERE, ".secrets"), 0o600)
    print("Secret metabase-grist completed, sync service restarted")


if __name__ == "__main__":
    sys.exit(main())
