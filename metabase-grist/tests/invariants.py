#!/usr/bin/env python3
"""The property the whole setup must hold: in Metabase, a user can query a Grist document if and only if Grist says
they own it (and the service account can read it).

For every test user (tests/lab.py adduser ...), the oracle is Grist's own answer through that user's session
(`access == "owners"` in the workspace listing), never the SQL query the sync service uses. Each user then tries,
in Metabase, to read every published database: a table through the query builder, and a native SQL query.

    python3 tests/invariants.py              # one check
    python3 tests/invariants.py --wait 120   # retry until consistent, for at most 120 s (the sync is periodic)
    python3 tests/invariants.py --loop 10    # check every 10 s until interrupted (Ctrl-C), then summarise

The sync is periodic, so a change in Grist reaches Metabase one interval later. In --loop mode a violation only
counts when it lasts more than --grace seconds (default 60), except the ones that must never happen at all.
Exit code 0 when consistent.
"""
import json
import sys
import time
import urllib.request

import lab

MANAGED = "grist-metabase-sync"


def reader_docs():
    """{doc_id: name} for what the service account can read in full in the team site."""
    key = lab.E.get("GRIST_SERVICE_API_KEY") or lab.dotenv()["GRIST_SERVICE_API_KEY"]
    status, workspaces = lab.request(urllib.request.build_opener(), "GET",
                                     f"{lab.GRIST}/api/orgs/{lab.TEAM}/workspaces",
                                     headers={"Authorization": "Bearer " + key})
    if status != 200:
        raise RuntimeError(f"reader listing: {status} {workspaces}")
    docs = {d["id"]: d["name"] for ws in workspaces if not ws.get("removedAt") for d in ws.get("docs", [])
            if d.get("access") and not d.get("removedAt")}
    # A document whose access rules hide something from a viewer cannot be downloaded by the reader: Grist refuses
    # /download and /sql alike. It is not publishable, and must not be readable in Metabase.
    for doc_id in list(docs):
        status, _ = lab.request(urllib.request.build_opener(), "GET",
                                f"{lab.GRIST}/api/docs/{doc_id}/sql?q=select%201",
                                headers={"Authorization": "Bearer " + key})
        if status == 403:
            del docs[doc_id]
    return docs


def owned_docs(user):
    status, workspaces = lab.grist(user, "GET", "/api/orgs/current/workspaces")
    if status in (403, 404):
        return set()  # not a member of the team site (any more): owns nothing in it
    if status != 200:
        raise RuntimeError(f"{user} listing: {status} {workspaces}")
    return {d["id"] for ws in workspaces if not ws.get("removedAt") for d in ws.get("docs", [])
            if d.get("access") == "owners" and not d.get("removedAt")}


def published():
    """{doc_id: {"db": id, "name": ..., "hold": bool, "table": first table id or None}} from Metabase, as admin."""
    status, dbs = lab.mb_admin("GET", "/api/database?include=tables")
    if status != 200:
        raise RuntimeError(f"database listing: {status} {dbs}")
    result = {}
    for db in dbs["data"]:
        details = db.get("details") or {}
        if db.get("engine") == "grist" and details.get("managed-by") == MANAGED:
            tables = [t for t in db.get("tables") or [] if t.get("active", True)]
            result[details["doc-id"]] = {"db": db["id"], "name": db["name"], "hold": bool(details.get("hold")),
                                         "table": tables[0]["id"] if tables else None,
                                         "synced": db.get("initial_sync_status") == "complete"}
    return result


def can_read(user, entry):
    """What `user` gets from the database: (query builder ok, native SQL ok)."""
    builder = False
    if entry["table"] is not None:
        status, r = lab.mb(user, "POST", "/api/dataset", {
            "database": entry["db"], "type": "query", "query": {"source-table": entry["table"], "limit": 1}})
        builder = status in (200, 202) and isinstance(r, dict) and not r.get("error") and "data" in r
    else:
        # a document with nothing to show yet (only Grist's untouched default table): the database itself answers
        builder = lab.mb(user, "GET", f"/api/database/{entry['db']}")[0] == 200
    status, r = lab.mb(user, "POST", "/api/dataset", {
        "database": entry["db"], "type": "native", "native": {"query": "select name from sqlite_master limit 1"}})
    native = status in (200, 202) and isinstance(r, dict) and not r.get("error") and "data" in r
    return builder, native


def check():
    """Violations as (kind, key, text). Kinds:
      "hard"    never acceptable, even briefly: native SQL, a database on hold that answers, a database open to
                another group in Metabase's permissions;
      "stale"   a user still reads a document they no longer own: acceptable for one sync interval after a change;
      "missing" an owner does not see their document yet: acceptable while the sync catches up.
    """
    found, notes = [], []
    users = lab.load_users()
    readable = reader_docs()
    pub = published()
    owned = {u: owned_docs(u) for u in users}

    _, groups = lab.mb_admin("GET", "/api/permissions/group")
    _, graph = lab.mb_admin("GET", "/api/permissions/graph")
    for doc_id, entry in pub.items():
        for g in groups:
            if g.get("magic_group_type") == "admin" or g["name"].endswith(f"[{doc_id}]"):
                continue
            perms = graph["groups"].get(str(g["id"]), {}).get(str(entry["db"]), {})
            if perms.get("create-queries", "no") != "no" and not entry["hold"]:
                found.append(("hard", ("graph", g["id"], doc_id),
                              f"group {g['name']!r} has create-queries={perms.get('create-queries')} "
                              f"on {entry['name']!r}"))

    # saved questions are readable by whoever can read their collection: "All Users" must have no shared collection
    _, cgraph = lab.mb_admin("GET", "/api/collection/graph")
    for g in groups:
        if g.get("magic_group_type") == "all-internal-users":
            for cid, level in cgraph["groups"].get(str(g["id"]), {}).items():
                if level != "none":
                    found.append(("hard", ("collection", cid), f"collection {cid} is open ({level}) to All Users"))

    for user in users:
        status, visible = lab.mb(user, "GET", "/api/database")
        visible_ids = {d["id"] for d in visible["data"]} if status == 200 else set()
        for doc_id, entry in pub.items():
            expected = doc_id in owned[user] and doc_id in readable
            builder, native = can_read(user, entry)
            where = f"{user} on {entry['name']!r} ({doc_id})"
            if native:
                found.append(("hard", ("native", user, doc_id), f"native SQL allowed: {where}"))
            if entry["hold"]:
                if builder:
                    found.append(("hard", ("hold", user, doc_id), f"database on hold answers: {where}"))
                continue
            if (builder or entry["db"] in visible_ids) and not expected:
                found.append(("stale", (user, doc_id),
                              f"{where} {'reads' if builder else 'lists'} a document they do not own now "
                              f"(owner={doc_id in owned[user]}, reader can read={doc_id in readable})"))
            if expected and not builder:
                found.append(("missing", (user, doc_id), f"{where} owns it but cannot query it"
                              + ("" if entry["synced"] and entry["table"] else " (not synced yet)")))
        for doc_id in owned[user] & set(readable):
            if doc_id not in pub:
                found.append(("missing", (user, doc_id), f"{user} owns {readable[doc_id]!r} ({doc_id}), not published"))
    for doc_id, entry in pub.items():
        if doc_id not in readable:
            notes.append(f"orphan: {entry['name']!r} ({doc_id}) is no longer readable in Grist")
    return found, notes


def main(argv):
    def opt(name, default):
        return int(argv[argv.index(name) + 1]) if name in argv else default

    wait, loop, grace = opt("--wait", 0), opt("--loop", 0), opt("--grace", 60)
    if loop:
        # A violation is "persistent" when the same one is seen without interruption for more than --grace seconds.
        import signal

        def stop(*_):
            raise KeyboardInterrupt
        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        first_seen, longest, hard, persistent, rounds = {}, {}, [], {}, 0
        try:
            while True:
                try:
                    found, _ = check()
                except Exception as e:  # noqa: BLE001
                    print(f"{time.strftime('%H:%M:%S')} check error: {e}", flush=True)
                    time.sleep(loop)
                    continue
                rounds, now = rounds + 1, time.time()
                current = {(kind, key): text for kind, key, text in found}
                for k in list(first_seen):
                    if k not in current:
                        del first_seen[k]
                for (kind, key), text in current.items():
                    first_seen.setdefault((kind, key), now)
                    age = now - first_seen[(kind, key)]
                    longest[(kind, key)] = max(longest.get((kind, key), 0), age)
                    if kind == "hard":
                        hard.append(f"{time.strftime('%H:%M:%S')} {text}")
                        print("   HARD " + text, flush=True)
                    elif age > grace and (kind, key) not in persistent:
                        persistent[(kind, key)] = f"{time.strftime('%H:%M:%S')} {kind} for {age:.0f}s: {text}"
                        print("   PERSISTENT " + persistent[(kind, key)], flush=True)
                counts = {k: sum(1 for kind, _ in current if kind == k) for k in ("hard", "stale", "missing")}
                print(f"{time.strftime('%H:%M:%S')} round {rounds}: {counts}", flush=True)
                time.sleep(loop)
        except KeyboardInterrupt:
            pass
        stale = [v for (kind, _), v in longest.items() if kind == "stale"]
        missing = [v for (kind, _), v in longest.items() if kind == "missing"]
        print(f"\n{rounds} rounds. hard violations: {len(hard)}; persistent (> {grace}s): {len(persistent)}")
        print(f"revocations seen late: {len(stale)} (longest {max(stale, default=0):.0f}s); "
              f"publications seen late: {len(missing)} (longest {max(missing, default=0):.0f}s)")
        print("\n".join(hard + list(persistent.values())))
        return 1 if hard or persistent else 0

    deadline = time.time() + wait
    while True:
        found, notes = check()
        if not found or time.time() >= deadline:
            break
        time.sleep(5)
    for kind, _, text in found:
        print(f"{kind.upper()}: {text}")
    for line in notes:
        print(line)
    print(f"\n{len(lab.load_users())} users x {len(published())} published documents: "
          + ("CONSISTENT" if not found else f"{len(found)} violation(s)"))
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
