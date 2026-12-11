#!/usr/bin/env python3
"""How does the sync hold with many documents? Creates N small documents as one test user, measures how long the
service takes to publish them all and how long a pass lasts afterwards, then deletes them.

    python3 tests/load_test.py 100 [user]        # default user: pat
    python3 tests/load_test.py 100 pat --keep    # leave the documents in place
"""
import sys
import time

import invariants
import lab


def pass_seconds():
    """Duration of a full pass, measured from outside: time between two changes of the pass counter."""
    import urllib.request
    def passes():
        return lab.request(urllib.request.build_opener(), "GET", lab.SYNC)[1]["passes"]
    start = passes()
    while passes() == start:
        time.sleep(0.2)
    t0, n = time.time(), passes()
    while passes() == n:
        time.sleep(0.2)
    return time.time() - t0


def main(argv):
    count = int(argv[0]) if argv else 50
    user = argv[1] if len(argv) > 1 and not argv[1].startswith("-") else "pat"
    status, workspaces = lab.grist(user, "GET", "/api/orgs/current/workspaces")
    ws = workspaces[0]["id"]
    print(f"interval between passes before: {pass_seconds():.1f}s")

    t0, docs = time.time(), []
    for i in range(count):
        status, doc = lab.grist(user, "POST", f"/api/workspaces/{ws}/docs", {"name": f"charge-{i:04d}"})
        if status != 200:
            raise SystemExit(f"create: {status} {doc}")
        lab.grist(user, "POST", f"/api/docs/{doc}/tables", {"tables": [{"id": "T", "columns": [
            {"id": "A", "fields": {"type": "Text"}}, {"id": "N", "fields": {"type": "Numeric"}}]}]})
        lab.grist(user, "POST", f"/api/docs/{doc}/tables/T/records",
                  {"records": [{"fields": {"A": f"ligne {j}", "N": j}} for j in range(20)]})
        docs.append(doc)
    print(f"{count} documents created in Grist in {time.time() - t0:.0f}s")

    t1 = time.time()
    while True:
        pub = invariants.published()
        done = sum(1 for d in docs if d in pub and not pub[d]["hold"] and pub[d]["table"] is not None)
        if done == count or time.time() - t1 > 1800:
            break
        time.sleep(5)
    print(f"{done}/{count} published and synced in Metabase {time.time() - t0:.0f}s after the first creation")
    print(f"interval between passes with {len(pub)} databases: {pass_seconds():.1f}s")
    entry = pub[docs[-1]]
    t = time.time()
    status, r = lab.mb(user, "POST", "/api/dataset", {"database": entry["db"], "type": "query",
                                                      "query": {"source-table": entry["table"], "aggregation": [["count"]]}})
    print(f"query on the last document as {user}: {status} {r['data']['rows'] if status in (200, 202) and 'data' in r else r} "
          f"in {time.time() - t:.1f}s")

    if "--keep" not in argv:
        for doc in docs:
            lab.grist(user, "DELETE", f"/api/docs/{doc}")
        print("documents deleted")
    return 0 if done == count else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
