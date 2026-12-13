#!/usr/bin/env python3
"""Move the attached files of a Grist team site's documents to Grist's external storage.

Grist keeps attached files inside each document unless the document is set to external attachment storage
(Document settings > Attachment storage). That is a setting of each document: Grist has no site-wide one. This script
applies it to the documents of a team site and moves the files already attached. A document whose files are stored
outside is light to download, which is all the Metabase connector needs.

It is not part of the connector. Run it by hand, with the API key of an owner of the team site:

    GRIST_URL=https://grist.example.com GRIST_ORG=equipe GRIST_API_KEY=... \\
        python3 externalize_attachments.py [--apply] [--doc DOC_ID ...] [--pause 20]

Without --apply it only reports where each document keeps its files. It can be run again at any time: a document
already set and transferred is left alone, so a later run only handles the documents created since.

Grist opens each document to answer (it stays in memory two to three minutes): --pause, the seconds between two
documents (default 20), keeps few of them open at the same time. Run it outside busy hours.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

URL = os.environ.get("GRIST_URL", "").rstrip("/")
ORG = os.environ.get("GRIST_ORG", "").strip()
KEY = os.environ.get("GRIST_API_KEY", "").strip()


def call(method, path, body=None):
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(URL + path, data=data, method=method,
                                     headers={"Authorization": "Bearer " + KEY, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            return json.loads(response.read() or b"null")
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"{method} {path} -> {e.code}: {e.read().decode(errors='replace')[:200]}") from None


def transfer(doc):
    """Start moving the document's files to its store and wait for the end. Returns Grist's last status."""
    status = call("POST", f"/api/docs/{doc}/attachments/transferAll")
    deadline = time.time() + 1800
    while (status["status"]["isRunning"] or status["status"]["pendingTransferCount"]) and time.time() < deadline:
        time.sleep(2)
        status = call("GET", f"/api/docs/{doc}/attachments/transferStatus")
    return status


def main(argv):
    if not (URL and ORG and KEY):
        raise SystemExit("set GRIST_URL, GRIST_ORG and GRIST_API_KEY")
    apply = "--apply" in argv
    pause = float(argv[argv.index("--pause") + 1]) if "--pause" in argv else 20
    only = {argv[i + 1] for i, a in enumerate(argv[:-1]) if a == "--doc"}

    docs = [(d["id"], f"{w['name']} / {d['name']}", d.get("access"))
            for w in call("GET", f"/api/orgs/{urllib.parse.quote(ORG, safe='')}/workspaces") for d in w["docs"]
            if not only or d["id"] in only]
    owned = [d for d in docs if d[2] == "owners"]
    for doc, name, access in docs:
        if access != "owners":
            print(f"skipped  {name} ({doc}): this account is not an owner of it")
    if not owned:
        raise SystemExit("no document to handle")
    if not call("GET", f"/api/docs/{owned[0][0]}/attachments/stores").get("stores"):
        raise SystemExit("this Grist has no external attachment store (it uses the storage of document snapshots: "
                         "S3 or MinIO, with GRIST_EXTERNAL_ATTACHMENTS_MODE left at 'snapshots')")

    failed = 0
    for i, (doc, name, _) in enumerate(owned):
        if i:
            time.sleep(pause)
        try:
            store = call("GET", f"/api/docs/{doc}/attachments/store")["type"]
            where = call("GET", f"/api/docs/{doc}/attachments/transferStatus").get("locationSummary")
            # "internal" or "mixed": files are still inside the document
            todo = [step for step, needed in (("set to external storage", store != "external"),
                                              ("move its files", where in ("internal", "mixed"))) if needed]
            if not todo:
                print(f"ok       {name} ({doc}): external storage, no file inside the document")
            elif not apply:
                print(f"to do    {name} ({doc}): {' and '.join(todo)} [storage: {store}, files: {where}]")
            else:
                if store != "external":
                    call("POST", f"/api/docs/{doc}/attachments/store", {"type": "external"})
                    where = call("GET", f"/api/docs/{doc}/attachments/transferStatus").get("locationSummary")
                moved = 0
                if where in ("internal", "mixed"):
                    status = transfer(doc)
                    moved, where = status["status"]["successes"], status.get("locationSummary")
                    if status["status"]["failures"] or where in ("internal", "mixed"):
                        raise RuntimeError(f"transfer incomplete: {json.dumps(status)}")
                print(f"done     {name} ({doc}): external storage, {moved} file(s) moved")
        except RuntimeError as e:
            failed += 1
            print(f"FAILED   {name} ({doc}): {e}")
    if not apply:
        print("\nnothing was changed; add --apply to do it")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
