#!/usr/bin/env python3
"""Does the SQL query of the sync service find the same owners as Grist itself?

The service reads document owners from Grist's home database (internal, undocumented tables). This test compares
that query with what Grist's REST API reports, document by document. Run it after every Grist upgrade, before
letting the service run against the new version.

For each document the given team owner can administer, Grist's answer is `GET /api/docs/<doc>/access`:
a user owns the document when their direct role, or their inherited role capped by `maxInheritedRole`, is "owners".

    GRIST_URL=http://localhost:8484 GRIST_ORG=equipe GRIST_OWNER_API_KEY=<key of a team owner> \
    GRIST_DB_DSN=postgresql://grist_metabase_ro:...@localhost:5433/grist python3 tests/owners_test.py

On the local bench, without GRIST_OWNER_API_KEY, it uses the `admin` test session and the values of .env.
Exit code 0 when every document matches.
"""
import os
import sys
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "sync"))
sys.path.insert(0, HERE)

import grist_metabase_sync as sync  # noqa: E402
import lab  # noqa: E402

RANK = {None: 0, "members": 0, "guests": 0, "viewers": 1, "editors": 2, "owners": 3}


def main():
    env = os.environ
    grist_url = env.get("GRIST_URL", lab.GRIST).rstrip("/")
    org = env.get("GRIST_ORG", lab.TEAM)
    dsn = env.get("GRIST_DB_DSN") or (
        f"postgresql://grist_metabase_ro:{lab.dotenv()['SYNC_DB_PASS']}@localhost:5433/grist")
    key = env.get("GRIST_OWNER_API_KEY")

    def grist(path):
        if key:
            return lab.request(urllib.request.build_opener(), "GET", grist_url + path,
                               headers={"Authorization": "Bearer " + key})
        return lab.grist("admin", "GET", path)

    status, workspaces = grist(f"/api/orgs/{urllib.parse.quote(org, safe='')}/workspaces")
    if status != 200:
        raise SystemExit(f"cannot list the team site: {status} {workspaces}")

    api_owners, api_direct, names, skipped = {}, {}, {}, 0
    for ws in workspaces:
        for doc in ws.get("docs", []):
            status, access = grist(f"/api/docs/{doc['id']}/access")
            if status != 200 or "maxInheritedRole" not in access:
                skipped += 1  # private to someone else, or we are not an owner: Grist hides the list
                continue
            cap = RANK[access.get("maxInheritedRole")]
            names[doc["id"]] = f"{ws['name']} / {doc['name']}"
            api_owners[doc["id"]], api_direct[doc["id"]] = set(), set()
            for user in access["users"]:
                email = user["email"].lower()
                if email in sync.SPECIAL_EMAILS:
                    continue
                direct = RANK[user.get("access")]
                inherited = min(RANK[user.get("parentAccess")], cap)
                if max(direct, inherited) == RANK["owners"]:
                    api_owners[doc["id"]].add(email)
                if direct == RANK["owners"]:
                    api_direct[doc["id"]].add(email)

    class Cfg:
        grist_dsn = dsn
        owners = "effective"

    sql_owners = sync.grist_owners(Cfg, list(api_owners))
    Cfg.owners = "direct"
    sql_direct = sync.grist_owners(Cfg, list(api_owners))

    failures = 0
    for doc_id in sorted(api_owners, key=names.get):
        for label, api, sql in (("owners", api_owners, sql_owners), ("direct owners", api_direct, sql_direct)):
            if api[doc_id] != sql[doc_id]:
                failures += 1
                print(f"FAIL {names[doc_id]} ({doc_id}) {label}: Grist says {sorted(api[doc_id])}, "
                      f"SQL says {sorted(sql[doc_id])}")
    print(f"{len(api_owners)} documents compared, {skipped} not visible to this account, {failures} difference(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
