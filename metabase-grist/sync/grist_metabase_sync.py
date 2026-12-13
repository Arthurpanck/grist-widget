#!/usr/bin/env python3
"""grist-metabase-sync: publish the documents of one Grist team site to Metabase, each to its Grist owners only.

Metabase (open source) lets only administrators add a database, and gives rights per group. This service does both
on behalf of the users, with no action from them. At every pass it

  1. lists the documents of the team site that its Grist service account can read (Grist REST API). The account
     is an owner of the team site, so that it can download documents whose access rules restrict what viewers
     read. A document cut off from the team's rights ("private") is not listed, so it never reaches Metabase;
  2. reads who owns each of them in Grist's home database (read-only PostgreSQL role, five tables, see
     grist-db-role.sql). Grist stores inheritance (team -> workspace -> document) as nested groups, so the owners of
     a document are the members of its "owners" group and of the groups nested in it;
  3. makes Metabase match: one database (engine "grist") and one group per document; the database is closed to
     every other group; the group's members are the Metabase users whose e-mail is an owner's.

The pass is a reconciliation: it compares what Grist says with what Metabase has and applies the difference, so it
can be interrupted, restarted or run twice without harm. It keeps no state of its own.

Rights are removed before they are granted, and a pass that cannot read Grist or its database changes nothing.

Environment (all required unless a default is given):
  GRIST_URL                  Grist as seen from this service, e.g. http://grist:8484
  GRIST_URL_FOR_METABASE     Grist as seen from Metabase (default: GRIST_URL)
  GRIST_ORG                  the team site: its domain ("equipe") or numeric id
  GRIST_API_KEY              API key of the service account; it is stored in each Metabase database, so set
                             MB_GRIST_ALLOWED_URLS on Metabase: the driver then sends it to that Grist only
  GRIST_DB_DSN               postgresql://grist_metabase_ro:...@grist-db:5432/grist
  METABASE_URL               e.g. http://metabase:3000
  METABASE_API_KEY           a Metabase API key of the Administrators group
  SYNC_INTERVAL_SECONDS      pause between passes (default 60)
  REFRESH_SECONDS            how often the driver asks Grist whether a queried document changed (default 30)
  OWNERS                     "effective" (default): direct owners and those who inherit ownership from the
                             workspace or the team; "direct": only owners named on the document itself
  ALLOW_NATIVE_SQL           "true" to let owners write SQL on their documents (default: query builder only)
  SHARED_COLLECTIONS         "closed" (default): the "All Users" group loses access to "Our analytics" and to every
                             other shared collection, so that a question saved by an owner on their document is
                             not readable by everybody (Metabase shows a saved question to whoever can read its
                             collection, whatever their rights on the database). Users keep their personal
                             collection; an administrator opens shared collections to chosen groups.
                             "untouched": leave collection permissions alone.
  ORPHAN_DELETE_AFTER_DAYS   delete the Metabase database of a document unreadable for this long (default 30;
                             -1: never). Deleting a database deletes the questions built on it.
  DATABASE_NAME              name of a document's database in Metabase, from {workspace} and {document}
                             (default "{workspace} / {document}"; for example "Grist · {document}")
  DATABASE_DESCRIPTION       its description in Metabase, from the same two fields (default: a sentence in French
                             saying that it is a Grist document, shown to its Grist owners)
  SCHEMA_SYNC_MIN_SECONDS    at most one Metabase schema sync per edited document in this time (default 60)
  ATTACHMENTS_MAX_MB         a document whose attached files weigh more than this, and more than its data, is read
                             without them (default 20; -1: always download documents whole)
  PORT                       health endpoint: /healthz, /status (default 8080; 0 to disable)
  DRY_RUN                    "true": log what would change, change nothing

    python3 grist_metabase_sync.py            # run forever
    python3 grist_metabase_sync.py --once     # one pass (exit code 1 if it failed)
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import os
import re
import signal
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

log = logging.getLogger("grist-metabase-sync")

MANAGED = "grist-metabase-sync"
GROUP_PREFIX = "Grist · "
GROUP_RE = re.compile(r"^Grist · .* \[([A-Za-z0-9_-]+)\]$")
ORPHAN_RE = re.compile(r"^\[inaccessible depuis (\d{4}-\d{2}-\d{2})\] ")
# Grist's built-in pseudo users: never owners of anything published.
SPECIAL_EMAILS = {"everyone@getgrist.com", "anon@getgrist.com", "support@getgrist.com", "preview@getgrist.com"}

OWNERS_SQL = """
WITH RECURSIVE owner_groups(doc_id, group_id, direct) AS (
    SELECT a.doc_id, a.group_id, true
      FROM acl_rules a JOIN groups g ON g.id = a.group_id
     WHERE a.doc_id = ANY(%s) AND g.name = 'owners'
  UNION
    SELECT og.doc_id, gg.subgroup_id, false
      FROM owner_groups og JOIN group_groups gg ON gg.group_id = og.group_id
)
SELECT og.doc_id, lower(l.email) AS email, bool_or(og.direct) AS direct
  FROM owner_groups og
  JOIN group_users gu ON gu.group_id = og.group_id
  JOIN logins l ON l.user_id = gu.user_id
 GROUP BY og.doc_id, lower(l.email)
"""


class Config:
    def __init__(self, env=os.environ):
        def flag(name):
            return env.get(name, "").strip().lower() in ("1", "true", "yes", "on")

        missing = [name for name in ("GRIST_URL", "GRIST_ORG", "GRIST_API_KEY", "GRIST_DB_DSN", "METABASE_URL",
                                     "METABASE_API_KEY") if not env.get(name, "").strip()]
        if missing:
            raise SystemExit("missing settings: " + ", ".join(missing))
        self.grist_url = env["GRIST_URL"].rstrip("/")
        self.grist_url_for_metabase = env.get("GRIST_URL_FOR_METABASE", self.grist_url).rstrip("/")
        self.grist_org = env["GRIST_ORG"].strip()
        self.grist_key = env["GRIST_API_KEY"].strip()
        self.grist_dsn = env["GRIST_DB_DSN"]
        self.metabase_url = env["METABASE_URL"].rstrip("/")
        self.metabase_key = env["METABASE_API_KEY"].strip()
        self.interval = int(env.get("SYNC_INTERVAL_SECONDS", "60"))
        self.refresh = int(env.get("REFRESH_SECONDS", "30"))
        self.owners = env.get("OWNERS", "effective").strip().lower()
        if self.owners not in ("effective", "direct"):
            raise SystemExit("OWNERS must be 'effective' or 'direct'")
        self.native_sql = flag("ALLOW_NATIVE_SQL")
        self.shared_collections = env.get("SHARED_COLLECTIONS", "closed").strip().lower()
        if self.shared_collections not in ("closed", "untouched"):
            raise SystemExit("SHARED_COLLECTIONS must be 'closed' or 'untouched'")
        self.orphan_days = int(env.get("ORPHAN_DELETE_AFTER_DAYS", "30"))
        self.schema_sync_min = int(env.get("SCHEMA_SYNC_MIN_SECONDS", "60"))
        self.attachments_max = int(env.get("ATTACHMENTS_MAX_MB", "20"))
        self.port = int(env.get("PORT", "8080"))
        self.dry_run = flag("DRY_RUN")
        global NAME_FORMAT, DESCRIPTION_FORMAT
        for setting in ("DATABASE_NAME", "DATABASE_DESCRIPTION"):
            text = env.get(setting, "").strip()
            if text:
                try:
                    text.format(workspace="w", document="d")
                except (KeyError, IndexError, ValueError):
                    raise SystemExit(f"{setting} may only use {{workspace}} and {{document}}")
                if setting == "DATABASE_NAME":
                    if "{document}" not in text:
                        raise SystemExit("DATABASE_NAME must contain {document}")
                    NAME_FORMAT = text
                else:
                    DESCRIPTION_FORMAT = text


class HttpError(Exception):
    def __init__(self, method, url, status, body):
        super().__init__(f"{method} {url} -> {status}: {body[:300]}")
        self.status, self.body = status, body


def http(method, url, headers, body=None, timeout=120):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, method=method, data=data,
                                 headers={"Content-Type": "application/json", **headers})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            text = resp.read().decode()
            return json.loads(text) if text else None
    except urllib.error.HTTPError as e:
        raise HttpError(method, url, e.code, e.read().decode(errors="replace")) from None


class Grist:
    """The team site as the service account sees it."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._email = None

    def account_email(self):
        """E-mail of the service account (lower case)."""
        if self._email is None:
            self._email = (self.get("/api/profile/user").get("email") or "").lower()
        return self._email

    def get(self, path):
        return http("GET", self.cfg.grist_url + path, {"Authorization": "Bearer " + self.cfg.grist_key})

    def readable_docs(self):
        """{doc_id: {"name", "workspace", "updated_at"}} for the documents of the team site the account can open."""
        docs = {}
        org = urllib.parse.quote(self.cfg.grist_org, safe="")
        for ws in self.get(f"/api/orgs/{org}/workspaces"):
            if ws.get("removedAt"):
                continue
            for doc in ws.get("docs", []):
                # in the trash, a fork, or a tutorial/template: not a document to publish
                if doc.get("removedAt") or doc.get("trunkId") or doc.get("type"):
                    continue
                if not doc.get("access"):
                    continue
                docs[doc["id"]] = {"name": doc["name"], "workspace": ws["name"], "updated_at": doc.get("updatedAt")}
        return docs

    STRUCTURE_MAX_BYTES = 32 * 1024 * 1024

    def structure(self, doc_id):
        """({table id: {column id: Grist's fields for it (type, label, widgetOptions, colRef, visibleCol)}},
        currency set for the whole document or None), read from a copy of the document without its rows nor its
        history. Unlike the tables API, that download does not make Grist open the document (load it in memory):
        reading the labels of a large document costs Grist no RAM. None when this Grist gives no such copy."""
        url = f"{self.cfg.grist_url}/api/docs/{doc_id}/download?nohistory=true&template=true"
        req = urllib.request.Request(url, headers={"Authorization": "Bearer " + self.cfg.grist_key})
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                data = resp.read(self.STRUCTURE_MAX_BYTES + 1)
        except urllib.error.HTTPError:
            return None
        if len(data) > self.STRUCTURE_MAX_BYTES:  # the rows were not left out: not a copy to hold in memory
            return None
        db = sqlite3.connect(":memory:")
        try:
            db.deserialize(data)
            tables = {}
            for table, col, ref, kind, label, options, visible in db.execute(
                    "select t.tableId, c.colId, c.id, c.type, c.label, c.widgetOptions, c.visibleCol"
                    " from _grist_Tables_column c join _grist_Tables t on t.id = c.parentId"):
                tables.setdefault(table, {})[col] = {"colRef": ref, "type": kind, "label": label,
                                                     "widgetOptions": options, "visibleCol": visible}
            settings = db.execute("select documentSettings from _grist_DocInfo").fetchone()
            return tables, json.loads((settings and settings[0]) or "{}").get("currency") or None
        except (sqlite3.Error, ValueError, AttributeError):
            return None
        finally:
            db.close()

    def columns(self, doc_id, table):
        """The same fields for one table through the tables API, which makes Grist open the document: only used
        when structure() gives nothing."""
        cols = self.get(f"/api/docs/{doc_id}/tables/{urllib.parse.quote(table, safe='')}/columns")["columns"]
        return {c["id"]: c["fields"] for c in cols}

    def default_currency(self, doc_id):
        """The currency set for the whole document, or None (through the SQL API: same remark as columns())."""
        try:
            sql = urllib.parse.quote("select documentSettings from _grist_DocInfo")
            records = self.get(f"/api/docs/{doc_id}/sql?q={sql}")["records"]
            return json.loads(records[0]["fields"]["documentSettings"] or "{}").get("currency") or None
        except (HttpError, LookupError, ValueError, TypeError):
            return None


def grist_owners(cfg: Config, doc_ids):
    """{doc_id: set of lower-case e-mails} from Grist's home database."""
    import psycopg  # imported here so that --help and the unit tests need no driver

    owners = {doc_id: set() for doc_id in doc_ids}
    if not doc_ids:
        return owners
    with psycopg.connect(cfg.grist_dsn, connect_timeout=10, autocommit=True) as conn:
        conn.execute("SET default_transaction_read_only = on")
        for doc_id, email, direct in conn.execute(OWNERS_SQL, (list(doc_ids),)):
            if email in SPECIAL_EMAILS:
                continue
            if cfg.owners == "direct" and not direct:
                continue
            owners[doc_id].add(email)
    return owners


def grist_sizes(cfg: Config, doc_ids):
    """{doc_id: (bytes of data, bytes of attached files)} as Grist last recorded them in its home database, for the
    documents it has measured. Attached files are stored inside the document and travel with every download."""
    import psycopg

    sizes = {}
    if not doc_ids:
        return sizes
    with psycopg.connect(cfg.grist_dsn, connect_timeout=10, autocommit=True) as conn:
        conn.execute("SET default_transaction_read_only = on")
        for doc_id, usage in conn.execute("SELECT id, usage FROM docs WHERE id = ANY(%s)", (list(doc_ids),)):
            try:
                usage = json.loads(usage) if isinstance(usage, str) else usage
                sizes[doc_id] = (int(usage["dataSizeBytes"]), int(usage["attachmentsSizeBytes"]))
            except (TypeError, KeyError, ValueError):
                continue
    return sizes


class Metabase:
    def __init__(self, cfg: Config):
        self.cfg = cfg

    def call(self, method, path, body=None):
        return http(method, self.cfg.metabase_url + path, {"x-api-key": self.cfg.metabase_key}, body)

    def write(self, method, path, body=None, what=""):
        """A change to Metabase: logged, and skipped in dry-run mode."""
        log.info("%s%s", "[dry-run] " if self.cfg.dry_run else "", what or f"{method} {path}")
        if self.cfg.dry_run:
            return None
        return self.call(method, path, body)

    def managed_databases(self):
        """({doc_id: database} for the databases this service created, [ids of all the other databases])."""
        result, others = {}, []
        for db in self.call("GET", "/api/database")["data"]:
            details = db.get("details") or {}
            if not (db.get("engine") == "grist" and details.get("managed-by") == MANAGED and details.get("doc-id")):
                others.append(db["id"])
            if db.get("engine") == "grist" and details.get("managed-by") == MANAGED and details.get("doc-id"):
                if details["doc-id"] in result:
                    log.warning("two Metabase databases for document %s: %s and %s; keeping the first",
                                details["doc-id"], result[details["doc-id"]]["id"], db["id"])
                    continue
                result[details["doc-id"]] = db
        return result, others

    def active_users(self):
        """{lower-case e-mail: user id}"""
        users, offset = {}, 0
        while True:
            page = self.call("GET", f"/api/user?limit=500&offset={offset}")
            data = page["data"] if isinstance(page, dict) else page
            for u in data:
                if u.get("is_active", True) and u.get("email"):
                    users[u["email"].lower()] = u["id"]
            offset += len(data)
            if not isinstance(page, dict) or not data or offset >= page.get("total", 0):
                return users

    def groups(self):
        return self.call("GET", "/api/permissions/group")

    def memberships(self):
        """{group id: {user id: membership id}}"""
        result = {}
        for user_id, entries in self.call("GET", "/api/permissions/membership").items():
            for m in entries:
                result.setdefault(m["group_id"], {})[int(user_id)] = m["membership_id"]
        return result


def is_all_users_group(group):
    return group.get("magic_group_type") == "all-internal-users" or group["name"] in ("All Users",
                                                                                      "Tous les utilisateurs")


def is_admin_group(group):
    return group.get("magic_group_type") == "admin" or group["name"] in ("Administrators", "Administrateurs")


def group_name(doc):
    return f"{GROUP_PREFIX}{doc['name'][:120]} [{doc['id']}]"


NAME_FORMAT = "{workspace} / {document}"
DESCRIPTION_FORMAT = ("Document Grist « {document} » (dossier « {workspace} »). Visible ici par ses propriétaires "
                      "Grist : pour y donner accès, ajoutez la personne comme propriétaire du document dans Grist.")


def database_name(doc):
    return NAME_FORMAT.format(workspace=doc["workspace"], document=doc["name"])[:250]


def database_description(doc):
    return DESCRIPTION_FORMAT.format(workspace=doc["workspace"], document=doc["name"])[:1000]


def daily_schedules(doc_id):
    """Metabase re-reads each database once a day instead of every hour; the service asks for a schema sync itself
    when a document was edited. Each read makes Grist open the document (tens of MB each while open), and Metabase
    starts daily jobs on the hour: the documents are spread over the 24 hours, by document id."""
    hour = int(hashlib.sha256(doc_id.encode()).hexdigest()[:8], 16) % 24
    return {"metadata_sync": {"schedule_type": "daily", "schedule_hour": hour, "schedule_minute": 0},
            "cache_field_values": {"schedule_type": "daily", "schedule_hour": (hour + 12) % 24, "schedule_minute": 0}}


NEW_PER_PASS = 20  # databases created per pass at most


class Reconciler:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.grist = Grist(cfg)
        self.mb = Metabase(cfg)
        # In-memory only, rebuilt after a restart at the cost of a few extra calls.
        self.retry_after = {}      # doc_id -> time before which creating its database is not retried
        self.seen_update = {}      # doc_id -> Grist updatedAt at the last schema sync we asked for
        self.synced_at = {}        # doc_id -> time of that sync
        self.present_pending = {}  # database id -> since when its Grist labels and formats are to (re)apply
        self.sync_budget = 0       # schema syncs still allowed in the current pass
        self.present_budget = 0    # databases whose presentation may still be applied in the current pass
        self.structures = {}       # doc id -> (updatedAt, its structure), while its presentation is pending
        self.sizes = {}            # doc id -> (bytes of data, bytes of attached files), from Grist's home database
        self.switch_failed = {}    # doc id -> when Metabase last refused to read it with or without attached files
        self.status = {"last_success": None, "last_error": None, "passes": 0, "summary": {}}

    # ---- desired permissions -----------------------------------------------------------------------------------

    def open_perms(self):
        return {"view-data": "unrestricted",
                "create-queries": "query-builder-and-native" if self.cfg.native_sql else "query-builder",
                "download": {"schemas": "full"}}

    CLOSED = {"view-data": "unrestricted", "create-queries": "no", "download": {"schemas": "none"}}

    @staticmethod
    def same_perms(current, wanted):
        current = current or {}
        download = current.get("download") or {}
        return (current.get("view-data") == wanted["view-data"]
                and current.get("create-queries", "no") == wanted["create-queries"]
                and (download.get("schemas", "none") if isinstance(download, dict) else download)
                == wanted["download"]["schemas"])

    # ---- one pass ----------------------------------------------------------------------------------------------

    def run_once(self):
        cfg, mb = self.cfg, self.mb
        summary = {"readable_docs": 0, "published": 0, "created": 0, "members_added": 0, "members_removed": 0,
                   "perms_fixed": 0, "orphans": 0, "deleted": 0, "skipped": 0, "errors": 0}

        # 1. What Grist says. Any failure here aborts the pass before Metabase is touched.
        docs = self.grist.readable_docs()
        for doc_id, doc in docs.items():
            doc["id"] = doc_id
        owners = grist_owners(cfg, list(docs))
        if cfg.attachments_max >= 0:
            try:
                self.sizes = grist_sizes(cfg, list(docs))
            except Exception as e:  # noqa: BLE001 - a Grist that records no sizes: documents are downloaded whole
                if self.sizes is not None:
                    log.warning("sizes of documents not read from Grist's database, documents are downloaded whole:"
                                " %s", e)
                self.sizes = None
        # The service account owns the whole team site: it is never an owner to let into Metabase.
        service_account = self.grist.account_email()
        for emails in owners.values():
            emails.discard(service_account)
        summary["readable_docs"] = len(docs)

        # 2. What Metabase has.
        dbs, other_dbs = mb.managed_databases()
        users = mb.active_users()
        groups = mb.groups()
        doc_groups = {}
        for g in groups:
            m = GROUP_RE.match(g["name"])
            if m:
                doc_groups[m.group(1)] = g
        memberships = mb.memberships()

        def members_wanted(doc_id):
            return {users[e] for e in owners.get(doc_id, ()) if e in users}

        # 3. Revocations first: nobody keeps a database whose document they no longer own, or that became unreadable.
        for doc_id, group in doc_groups.items():
            wanted = members_wanted(doc_id) if doc_id in docs else set()
            current = memberships.get(group["id"], {})
            if current and not wanted:
                mb.write("PUT", f"/api/permissions/membership/{group['id']}/clear",
                         what=f"- group {group['name']!r} emptied ({len(current)} members)")
                summary["members_removed"] += len(current)
                continue
            for user_id, membership_id in current.items():
                if user_id not in wanted:
                    mb.write("DELETE", f"/api/permissions/membership/{membership_id}",
                             what=f"- user {user_id} leaves group {group['name']!r}")
                    summary["members_removed"] += 1

        # 3b. Saved questions: Metabase shows them to whoever can read their collection. Keep "All Users" out of the
        #     shared collections, or one owner saving a question in "Our analytics" publishes their document.
        collections_ok = True
        if cfg.shared_collections == "closed":
            try:
                collections_ok = self.close_shared_collections(groups)
            except HttpError as e:
                collections_ok = False
                summary["errors"] += 1
                log.error("shared collections not closed, no access is granted in this pass: %s", e)

        # 4. Groups and databases for newly published documents. A database is only created once one of its owners
        #    has a Metabase account; its group exists (empty) before it does.
        now = time.time()
        for doc_id, doc in docs.items():
            if not members_wanted(doc_id):
                continue
            if summary["created"] >= NEW_PER_PASS and doc_id not in dbs:
                continue  # the rest at the next pass: a pass stays short, so revocations are never held up for long
            try:
                if doc_id not in doc_groups:
                    group = mb.write("POST", "/api/permissions/group", {"name": group_name(doc)},
                                     what=f"+ group {group_name(doc)!r}")
                    if group:
                        doc_groups[doc_id] = group
                        groups.append(group)
                if doc_id not in dbs and self.retry_after.get(doc_id, 0) <= now:
                    db = mb.write("POST", "/api/database", {
                        "engine": "grist", "name": database_name(doc), "description": database_description(doc),
                        "details": self.details(doc_id, hold=True),
                        "schedules": daily_schedules(doc_id),
                    }, what=f"+ database {database_name(doc)!r} ({doc_id})")
                    if db:
                        dbs[doc_id] = db
                        summary["created"] += 1
            except HttpError as e:
                # Typically: the service account is not an owner and access rules keep it from reading all of the document.
                self.retry_after[doc_id] = now + 3600
                summary["skipped"] += 1
                log.warning("cannot publish %r (%s), next try in an hour: %s", doc["name"], doc_id, e)

        # 5. Permissions: every managed database is closed to every group but Administrators and its own.
        graph = mb.call("GET", "/api/permissions/graph")
        changes = {}
        for doc_id, db in dbs.items():
            own = doc_groups.get(doc_id, {}).get("id")
            for g in groups:
                if is_admin_group(g):
                    continue
                wanted = self.open_perms() if g["id"] == own else self.CLOSED
                current = graph["groups"].get(str(g["id"]), {}).get(str(db["id"]))
                if not self.same_perms(current, wanted):
                    changes.setdefault(str(g["id"]), {})[str(db["id"])] = wanted
                    summary["perms_fixed"] += 1
        # Metabase gives a new group full access to every existing database: the groups of this service get none on
        # the databases it does not manage (an administrator's warehouse, say).
        for group in doc_groups.values():
            for db_id in other_dbs:
                current = graph["groups"].get(str(group["id"]), {}).get(str(db_id))
                if not self.same_perms(current, self.CLOSED):
                    changes.setdefault(str(group["id"]), {})[str(db_id)] = self.CLOSED
                    summary["perms_fixed"] += 1
        perms_ok = collections_ok
        if changes:
            try:
                mb.write("PUT", "/api/permissions/graph?skip-graph=true",
                         {"revision": graph["revision"], "groups": changes},
                         what=f"~ permissions: {summary['perms_fixed']} (group, database) pairs set")
            except HttpError as e:
                perms_ok = False
                summary["errors"] += 1
                log.error("permissions not applied, no access is granted in this pass: %s", e)

        # 6. Only now, release the databases created on hold and let the owners in. A database is released once the
        #    permissions *read back* from Metabase show it closed.
        if perms_ok and changes and not cfg.dry_run:
            graph = mb.call("GET", "/api/permissions/graph")
        if perms_ok:
            for doc_id, db in dbs.items():
                if not self.closed_in(graph, db, doc_groups.get(doc_id), groups):
                    if not cfg.dry_run:
                        log.error("database %s is not closed in Metabase's permissions: not released", db["id"])
                        summary["errors"] += 1
                    continue
                if (db.get("details") or {}).get("hold") and doc_id in docs:
                    try:
                        mb.write("PUT", f"/api/database/{db['id']}", {"details": self.details(doc_id, hold=False)},
                                 what=f"~ database {db['id']} released")
                        mb.write("POST", f"/api/database/{db['id']}/sync_schema", what=f"~ sync of database {db['id']}")
                        self.present_pending[db["id"]] = now
                        self.seen_update[doc_id] = docs[doc_id]["updated_at"]
                        self.synced_at[doc_id] = now
                    except HttpError as e:
                        summary["errors"] += 1
                        log.error("database %s not released: %s", db["id"], e)
            for doc_id, doc in docs.items():
                group = doc_groups.get(doc_id)
                if not group or doc_id not in dbs or not self.closed_in(graph, dbs[doc_id], group, groups):
                    continue
                if any(not self.same_perms(graph["groups"].get(str(group["id"]), {}).get(str(db_id)), self.CLOSED)
                       for db_id in other_dbs):
                    if not cfg.dry_run:
                        log.error("group %r still has access to a database this service does not manage: no member "
                                  "added", group["name"])
                        summary["errors"] += 1
                    continue
                current = memberships.get(group["id"], {})
                for user_id in members_wanted(doc_id) - set(current):
                    try:
                        mb.write("POST", "/api/permissions/membership", {"group_id": group["id"], "user_id": user_id},
                                 what=f"+ user {user_id} joins group {group['name']!r}")
                        summary["members_added"] += 1
                    except HttpError as e:
                        summary["errors"] += 1
                        log.error("membership not added: %s", e)

        # 7. Upkeep of published documents: names, the service account's key, schema syncs, labels.
        self.sync_budget = self.present_budget = 5
        for doc_id, db in dbs.items():
            if doc_id not in docs:
                continue
            if self.status["passes"] == 0:  # after a restart, every published document is visited once
                self.present_pending.setdefault(db["id"], now - 60)
            doc = docs[doc_id]
            try:
                self.upkeep(doc, db, doc_groups.get(doc_id), now)
            except HttpError as e:
                summary["errors"] += 1
                log.error("upkeep of %r failed: %s", doc["name"], e)

        # 8. Documents that are no longer readable: their group was emptied in step 3; mark, and delete after the
        #    grace period.
        today = dt.date.today()
        for doc_id, db in dbs.items():
            if doc_id in docs:
                continue
            summary["orphans"] += 1
            try:
                m = ORPHAN_RE.match(db["name"])
                if not m:
                    mb.write("PUT", f"/api/database/{db['id']}",
                             {"name": f"[inaccessible depuis {today.isoformat()}] {db['name']}"[:254]},
                             what=f"~ database {db['id']} ({doc_id}) marked inaccessible")
                elif 0 <= cfg.orphan_days <= (today - dt.date.fromisoformat(m.group(1))).days:
                    mb.write("DELETE", f"/api/database/{db['id']}", what=f"- database {db['name']!r} deleted")
                    if doc_id in doc_groups:
                        mb.write("DELETE", f"/api/permissions/group/{doc_groups[doc_id]['id']}",
                                 what=f"- group {doc_groups[doc_id]['name']!r} deleted")
                    summary["deleted"] += 1
            except HttpError as e:
                summary["errors"] += 1
                log.error("orphan %s: %s", db["id"], e)
        # groups left without a database (database deleted by hand): remove them
        for doc_id, group in doc_groups.items():
            if doc_id not in dbs and doc_id not in docs:
                try:
                    mb.write("DELETE", f"/api/permissions/group/{group['id']}",
                             what=f"- group {group['name']!r} deleted (no database)")
                except HttpError as e:
                    summary["errors"] += 1
                    log.error("group %s: %s", group["id"], e)

        summary["published"] = sum(1 for d in dbs if d in docs)
        return summary

    def close_shared_collections(self, groups):
        """No access for "All Users" to any shared collection. True when that holds (or was just applied)."""
        all_users = next((g for g in groups if is_all_users_group(g)), None)
        if all_users is None:
            log.error("Metabase group 'All Users' not found: shared collections not checked")
            return False
        graph = self.mb.call("GET", "/api/collection/graph")
        opened = {cid: "none" for cid, level in graph["groups"].get(str(all_users["id"]), {}).items()
                  if level != "none"}
        if opened:
            self.mb.write("PUT", "/api/collection/graph",
                          {"revision": graph["revision"], "groups": {str(all_users["id"]): opened}},
                          what=f"~ shared collections closed to All Users: {sorted(opened)}")
        return True

    def closed_in(self, graph, db, own_group, groups):
        """True when, in `graph`, `db` is closed to every group but Administrators and its own."""
        for g in groups:
            if is_admin_group(g) or (own_group and g["id"] == own_group["id"]):
                continue
            if not self.same_perms(graph["groups"].get(str(g["id"]), {}).get(str(db["id"])), self.CLOSED):
                return False
        return True

    def key_id(self):
        """Tells which Grist key a database was given (Metabase never returns the key itself)."""
        return hashlib.sha256(self.cfg.grist_key.encode()).hexdigest()[:12]

    def without_attachments(self, doc_id, current=False):
        """Whether Metabase reads this document without its attached files (structure, then rows through Grist's SQL
        endpoint) rather than downloading it whole. Worth it when the files are the bulk of the document: nothing of
        them travels, but Grist has to open the document, which costs it memory in proportion to the data.
        `current` is the present choice: it is only reversed once the sizes have clearly changed."""
        limit, size = self.cfg.attachments_max, (self.sizes or {}).get(doc_id)
        if limit < 0:
            return False
        if not size:
            return current
        data, files = size
        if current:
            return files > limit * 2**20 / 2 and files > data / 2
        return files > limit * 2**20 and files > data

    def details(self, doc_id, hold=False, skip_attachments=None):
        if skip_attachments is None:
            skip_attachments = self.without_attachments(doc_id)
        details = {"grist-url": self.cfg.grist_url_for_metabase, "doc-id": doc_id, "api-key": self.cfg.grist_key,
                   "refresh-seconds": self.cfg.refresh, "respect-access-rules": False,
                   "skip-attachments": bool(skip_attachments),
                   "managed-by": MANAGED, "key-id": self.key_id(), "let-user-control-scheduling": True,
                   # The driver shows an empty document while this is true: Metabase opens a new database to
                   # "All Users" before this service can close it. (Metabase merges details: always send it.)
                   "hold": bool(hold)}
        return details

    def upkeep(self, doc, db, group, now):
        mb, doc_id = self.mb, doc["id"]
        details = db.get("details") or {}
        if details.get("hold"):
            return
        if db["name"] != database_name(doc):
            mb.write("PUT", f"/api/database/{db['id']}", {"name": database_name(doc)},
                     what=f"~ database {db['id']} renamed {database_name(doc)!r}")
        if (db.get("description") or "") != database_description(doc):
            mb.write("PUT", f"/api/database/{db['id']}", {"description": database_description(doc)},
                     what=f"~ database {db['id']}: description updated")
        if group and group["name"] != group_name(doc):
            mb.write("PUT", f"/api/permissions/group/{group['id']}", {"name": group_name(doc)},
                     what=f"~ group {group['id']} renamed {group_name(doc)!r}")
        reading = bool(details.get("skip-attachments"))
        skip = self.without_attachments(doc_id, reading)
        if skip != reading and now - self.switch_failed.get(doc_id, 0) < 3600:
            skip = reading
        if skip != reading:
            data, files = self.sizes[doc_id]
            try:
                mb.write("PUT", f"/api/database/{db['id']}", {"details": self.details(doc_id, skip_attachments=skip)},
                         what=f"~ database {db['id']}: now read {'without its attached files' if skip else 'whole'}"
                              f" ({files / 2**20:.0f} MB of attached files, {data / 2**20:.0f} MB of data)")
            except HttpError as e:
                # Metabase reads the document at once to check the new settings and gives up after 10 seconds: a
                # very large document stays as it is, and is not tried again at every pass.
                self.switch_failed[doc_id] = now
                log.warning("database %s keeps its way of reading %r, tried again in an hour: %s",
                            db["id"], doc["name"], e)
        elif (details.get("grist-url") != self.cfg.grist_url_for_metabase
                or details.get("key-id") != self.key_id()
                or int(details.get("refresh-seconds") or 0) != self.cfg.refresh):
            mb.write("PUT", f"/api/database/{db['id']}", {"details": self.details(doc_id, skip_attachments=skip)},
                     what=f"~ database {db['id']}: connection settings updated")
        # The document was edited: its tables or columns may have changed. Ask Metabase for a schema sync, at most
        # once per document per SCHEMA_SYNC_MIN_SECONDS and a few per pass (each sync downloads the document).
        # After a restart nothing is remembered: documents edited in the last 24 hours are synced once.
        if doc_id in self.seen_update:
            edited = doc["updated_at"] != self.seen_update[doc_id]
        else:
            edited = self.edited_recently(doc["updated_at"])
            if not edited:
                self.seen_update[doc_id] = doc["updated_at"]
        if (edited and self.sync_budget > 0
                and now - self.synced_at.get(doc_id, 0) >= self.cfg.schema_sync_min):
            self.sync_budget -= 1
            try:
                mb.write("POST", f"/api/database/{db['id']}/sync_schema",
                         what=f"~ sync of database {db['id']} (edited)")
                self.seen_update[doc_id] = doc["updated_at"]
            except HttpError as e:
                # Typically the document was deleted or closed to the service account since this pass listed it.
                log.warning("schema sync of %r (%s) refused, retried later: %s", doc["name"], doc_id, e)
            self.synced_at[doc_id] = now
            self.present_pending[db["id"]] = now
        elif db["id"] in self.present_pending and self.present_budget > 0:
            since = self.present_pending[db["id"]]
            if now - since >= 20 and db.get("initial_sync_status") == "complete":
                self.present_budget -= 1
                changed = self.apply_presentation(db["id"], doc_id, doc["updated_at"])
                # Metabase reads the tables one after the other: come back until a visit finds nothing left to do
                if (not changed and now - since >= 60) or now - since >= 900:
                    del self.present_pending[db["id"]]
                    self.structures.pop(doc_id, None)

    @staticmethod
    def edited_recently(updated_at, hours=24):
        try:
            when = dt.datetime.fromisoformat(str(updated_at).replace("Z", "+00:00"))
        except ValueError:
            return False
        return (dt.datetime.now(dt.timezone.utc) - when).total_seconds() < hours * 3600

    def apply_presentation(self, db_id, doc_id, version=None):
        """What Grist knows about a column and a SQLite file cannot carry: its label ("Date de commande"), the column
        shown in place of a reference (the client's name rather than its row number), currency and percent formats.
        Returns the number of changes made to Metabase."""
        if self.cfg.dry_run:
            return 0
        mb = self.mb
        meta = mb.call("GET", f"/api/database/{db_id}/metadata?include_hidden=true")
        cached = self.structures.get(doc_id)
        if not cached or cached[0] != version or version is None:
            cached = self.structures[doc_id] = (version, self.grist.structure(doc_id))
        grist, by_ref, currency = {}, {}, False
        if cached[1]:
            everything, currency = cached[1]
            grist = {t["name"]: everything[t["name"]] for t in meta.get("tables", []) if t["name"] in everything}
        else:
            for table in meta.get("tables", []):
                try:
                    grist[table["name"]] = self.grist.columns(doc_id, table["name"])
                except HttpError:
                    continue
        for table, cols in grist.items():
            for col_id, info in cols.items():
                by_ref[info.get("colRef")] = (table, col_id)
        fields = {(t["name"], f["name"]): f for t in meta.get("tables", []) for f in t.get("fields", [])}
        changes, shown_for_refs = 0, set()
        for (table, name), field in fields.items():
            info = grist.get(table, {}).get(name)
            if not info:
                continue
            kind = str(info.get("type", "")).split(":")[0]
            try:
                options = json.loads(info.get("widgetOptions") or "{}")
            except ValueError:
                options = {}
            wanted, semantic, settings = {}, None, {}
            label = info.get("label")
            if label and label != name and label != field.get("display_name"):
                wanted["display_name"] = label
            if kind in ("Numeric", "Int") and options.get("numMode") == "percent":
                semantic = "type/Percentage"
            elif kind in ("Numeric", "Int") and options.get("numMode") == "currency":
                if not options.get("currency") and currency is False:
                    currency = self.grist.default_currency(doc_id)
                code = options.get("currency") or currency
                if code:  # without a known currency, a plain number is better than the wrong symbol
                    semantic, settings = "type/Currency", {"currency": code}
            if semantic and field.get("semantic_type") != semantic:
                wanted["semantic_type"] = semantic
            merged = {**(field.get("settings") or {}), **settings}
            if merged != (field.get("settings") or {}):
                wanted["settings"] = merged
            if wanted:
                mb.call("PUT", f"/api/field/{field['id']}", wanted)
                changes += 1
            if kind == "Ref" and info.get("visibleCol"):
                target = by_ref.get(info["visibleCol"])
                shown = fields.get(target) if target else None
                if shown and target[0] == str(info["type"])[4:]:
                    # the database metadata does not carry this setting: ask for the field itself
                    current = mb.call("GET", f"/api/field/{field['id']}").get("dimensions") or []
                    current = current if isinstance(current, list) else [current]
                    if not any(d.get("type") == "external" and d.get("human_readable_field_id") == shown["id"]
                               for d in current):
                        mb.call("POST", f"/api/field/{field['id']}/dimension",
                                {"type": "external", "name": wanted.get("display_name") or field["display_name"],
                                 "human_readable_field_id": shown["id"]})
                        changes += 1
                    if str(grist[target[0]][target[1]].get("type")) == "Text":
                        shown_for_refs.add(target)
        # the column Grist shows for a row is the row's name
        for key in shown_for_refs:
            if fields[key].get("semantic_type") in (None, "type/Category"):
                mb.call("PUT", f"/api/field/{fields[key]['id']}", {"semantic_type": "type/Name"})
                changes += 1
        if changes:
            log.info("~ database %s: %d labels, formats and reference displays applied", db_id, changes)
        return changes

    # ---- loop --------------------------------------------------------------------------------------------------

    def safe_pass(self):
        started = time.time()
        try:
            summary = self.run_once()
            self.status.update(last_success=time.time(), summary=summary, last_error=None)
            changed = {k: v for k, v in summary.items() if v and k not in ("readable_docs", "published", "orphans")}
            log.log(logging.INFO if changed else logging.DEBUG, "pass ok in %.1fs: %s", time.time() - started, summary)
            return summary["errors"] == 0
        except Exception as e:  # noqa: BLE001 - a failed pass must never stop the loop
            self.status["last_error"] = f"{type(e).__name__}: {e}"[:500]
            log.error("pass failed, nothing more is changed until the next one: %s", self.status["last_error"])
            return False
        finally:
            self.status["passes"] += 1


def serve_health(reconciler: Reconciler, port: int):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            st = reconciler.status
            age = None if st["last_success"] is None else time.time() - st["last_success"]
            healthy = age is not None and age < max(180, 3 * reconciler.cfg.interval)
            if self.path == "/healthz":
                code, body = (200, {"ok": True}) if healthy or st["passes"] == 0 else (503, {"ok": False})
            elif self.path == "/status":
                code, body = 200, {"healthy": healthy, "seconds_since_last_success": age,
                                   "passes": st["passes"], "last_error": st["last_error"], "summary": st["summary"]}
            else:
                code, body = 404, {"error": "not found"}
            payload = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def main(argv):
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO").upper(), stream=sys.stdout,
                        format="%(asctime)s %(levelname)s %(message)s")
    cfg = Config()
    reconciler = Reconciler(cfg)
    if "--once" in argv:
        return 0 if reconciler.safe_pass() else 1
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    if cfg.port:
        serve_health(reconciler, cfg.port)
    log.info("started: team %r of %s -> %s, every %ds%s", cfg.grist_org, cfg.grist_url, cfg.metabase_url,
             cfg.interval, " (dry run)" if cfg.dry_run else "")
    while not stop.is_set():
        reconciler.safe_pass()
        stop.wait(cfg.interval)
    log.info("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
