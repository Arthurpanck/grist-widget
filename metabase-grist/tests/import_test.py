#!/usr/bin/env python3
"""How a Grist document arrives in Metabase: tables, column types, references, values, presentation.

Creates the document of import_doc.py as a test user, waits for the sync service to publish it, then checks what
that user gets in Metabase. Needs the docker compose stack with the sync service (see tests/README.md).

    python3 tests/import_test.py [--user alice] [--keep] [--attachments 30]

With --attachments N, a file of N MB is attached to the document first: the sync service must then have Metabase read
the document without its attached files, and every check below must hold all the same.
"""
import sys
import time

import import_doc
import invariants
import lab

failures = []


def check(label, ok, detail=""):
    print(("ok   " if ok else "FAIL ") + label + ("" if ok else f"   -> {detail}"))
    if not ok:
        failures.append(label)


def wait(what, probe, seconds=240):
    deadline = time.time() + seconds
    while time.time() < deadline:
        value = probe()
        if value:
            return value
        time.sleep(3)
    raise SystemExit(f"timeout: {what}")


def main(argv):
    user = argv[argv.index("--user") + 1] if "--user" in argv else "alice"
    megabytes = float(argv[argv.index("--attachments") + 1]) if "--attachments" in argv else 0
    doc = import_doc.create(user, "Import complet (test)")
    print("document", doc)
    try:
        if megabytes:
            import_doc.attach(user, doc, megabytes)
        run(user, doc, megabytes)
    finally:
        if "--keep" not in argv:
            lab.grist(user, "DELETE", f"/api/docs/{doc}")
    print("\nALL OK" if not failures else f"\n{len(failures)} FAILED: {failures}")
    return 1 if failures else 0


def run(user, doc, megabytes=0):
    db = wait("publication", lambda: (lambda e: e and not e["hold"] and e["synced"] and e["db"])(
        invariants.published().get(doc)))
    if megabytes:
        def skipped():
            status, database = lab.mb_admin("GET", f"/api/database/{db}")
            return status == 200 and database["details"].get("skip-attachments") is True
        started = time.time()
        wait("the choice to read the document without its attached files", skipped)
        check(f"read without its {megabytes:g} MB of attached files ({time.time() - started:.0f} s after publication)",
              True)

    def metadata():
        status, meta = lab.mb(user, "GET", f"/api/database/{db}/metadata")
        return meta if status == 200 else None

    def presented():
        meta = metadata()
        fields = {(t["name"], f["name"]): f for t in (meta or {}).get("tables", []) for f in t["fields"]}
        f = fields.get(("Produits", "Prix_unitaire"))
        return meta if f and f["display_name"] == "Prix unitaire" and f["semantic_type"] == "type/Currency" else None

    meta = wait("tables", lambda: (lambda m: m and len(m["tables"]) >= 3 and m)(metadata()))
    T = {t["name"]: t for t in meta["tables"]}
    check("only the user's tables (no Grist internals, no summary table, no untouched Table1)",
          sorted(T) == ["Clients", "Commandes", "Produits"], sorted(T))

    meta = wait("labels and formats (applied by the sync service)", presented)
    T = {t["name"]: t for t in meta["tables"]}
    F = {(t["name"], f["name"]): f for t in meta["tables"] for f in t["fields"]}
    by_id = {f["id"]: key for key, f in F.items()}

    check("attachments column left out", ("Commandes", "Justificatif") not in F)
    check("helper and sort columns left out",
          not [k for k in F if k[1].startswith("gristHelper_") or k[1] == "manualSort"])
    types = {"Client": "Integer", "Produit": "Integer", "Quantite": "Integer", "Remise": "Float",
             "Date_commande": "Date", "Cree_le": "DateTime", "Statut": "Text", "Etiquettes": "Text",
             "Produits_lies": "Text", "Payee": "Boolean", "Commentaire": "Text", "Montant_HT": "Float",
             "Ville_client": "Text", "Ratio": "Float", "Saisie_libre": "Float"}
    got = {c: F[("Commandes", c)]["base_type"][5:] for c in types if ("Commandes", c) in F}
    check("column types", got == types, {c: (got.get(c), t) for c, t in types.items() if got.get(c) != t})
    check("no date kept as a number", all(F[k].get("coercion_strategy") is None for k in F))

    fks = {key: by_id.get(f.get("fk_target_field_id")) for key, f in F.items() if f.get("fk_target_field_id")}
    check("references are foreign keys",
          fks == {("Commandes", "Client"): ("Clients", "id"), ("Commandes", "Produit"): ("Produits", "id")}, fks)
    status, reverse = lab.mb(user, "GET", f"/api/table/{T['Clients']['id']}/fks")
    check("the link is known from the referenced table too (join proposals, drill-through)",
          status == 200 and [(x["origin"]["table"]["name"], x["origin"]["name"]) for x in reverse]
          == [("Commandes", "Client")], reverse)

    labels = {("Commandes", "Quantite"): "Quantité", ("Commandes", "Date_commande"): "Date de commande",
              ("Commandes", "Cree_le"): "Créé le", ("Commandes", "Etiquettes"): "Étiquettes",
              ("Commandes", "Produits_lies"): "Produits liés", ("Commandes", "Payee"): "Payée",
              ("Commandes", "Montant_HT"): "Montant HT", ("Commandes", "Ville_client"): "Ville du client",
              ("Produits", "Libelle"): "Libellé", ("Produits", "Prix_unitaire"): "Prix unitaire"}
    got = {k: F[k]["display_name"] for k in labels}
    check("Grist labels as display names", got == labels, {k: v for k, v in got.items() if labels[k] != v})
    check("currency", F[("Produits", "Prix_unitaire")]["semantic_type"] == "type/Currency"
          and (F[("Produits", "Prix_unitaire")].get("settings") or {}).get("currency") == "EUR",
          F[("Produits", "Prix_unitaire")].get("settings"))
    check("percentage", F[("Commandes", "Remise")]["semantic_type"] == "type/Percentage",
          F[("Commandes", "Remise")]["semantic_type"])
    check("formula shown in the column description", "Formule" in (F[("Commandes", "Montant_HT")].get("description") or ""),
          F[("Commandes", "Montant_HT")].get("description"))

    def shown(column):
        status, field = lab.mb(user, "GET", f"/api/field/{F[('Commandes', column)]['id']}")
        dims = field.get("dimensions") or []
        return by_id.get(dims[0].get("human_readable_field_id")) if dims else None

    wait("reference display", lambda: shown("Client") and shown("Produit"), 120)
    check("a reference shows the column Grist shows",
          (shown("Client"), shown("Produit")) == (("Clients", "Nom"), ("Produits", "Libelle")),
          (shown("Client"), shown("Produit")))

    def rows(query):
        status, r = lab.mb(user, "POST", "/api/dataset", {"database": db, **query})
        if status != 202 or r.get("error"):
            raise SystemExit(f"query failed: {status} {str(r.get('error') or r)[:400]}")
        return [c["name"] for c in r["data"]["cols"]], r["data"]["rows"]

    C = T["Commandes"]["id"]
    fid = lambda t, c: F[(t, c)]["id"]
    field = lambda t, c, opts=None: ["field", fid(t, c), opts]
    names, data = rows({"type": "query", "query": {"source-table": C, "order-by": [["asc", field("Commandes", "id")]]}})
    R = [dict(zip(names, r)) for r in data]
    check("dates", [str(r["Date_commande"] or "")[:10] for r in R] == ["2026-01-15", "2026-02-03", "", "2025-12-31"],
          [r["Date_commande"] for r in R])
    check("date-times in the column's time zone (Europe/Paris)",
          [str(r["Cree_le"] or "")[:16] for r in R] == ["2026-01-15T20:00", "2026-02-04T00:30", "", "2026-01-01T00:30"],
          [r["Cree_le"] for r in R])
    check("booleans", [r["Payee"] for r in R] == [True, False, False, True], [r["Payee"] for r in R])
    check("empty reference is empty, not 0", [r["Produit"] for r in R] == [1, 2, None, 3], [r["Produit"] for r in R])
    check("choice list as text", R[0]["Etiquettes"] == "Urgent, B2B" and R[2]["Etiquettes"] is None, R[0]["Etiquettes"])
    check("reference list by the shown column", R[0]["Produits_lies"] == "Support, Ancienne offre", R[0]["Produits_lies"])
    check("formula error is empty", R[2]["Ratio"] is None and R[0]["Ratio"] == 3, [r["Ratio"] for r in R])
    check("text typed in a numeric column is empty", [r["Saisie_libre"] for r in R] == [12.5, None, None, 7],
          [r["Saisie_libre"] for r in R])
    check("untyped formula column", [r["Ville_client"] for r in R] == ["Rennes", "Rennes", "Lyon", "Rennes"],
          [r["Ville_client"] for r in R])
    check("the shown column comes with the reference", R[0].get("Nom") == "Dupont SA" and R[0].get("Libelle") == "Licence Pro",
          names)

    def agg(aggregation, breakout=None, filter_=None):
        query = {"source-table": C, "aggregation": [aggregation]}
        if breakout:
            query["breakout"] = [breakout]
        if filter_:
            query["filter"] = filter_
        return rows({"type": "query", "query": query})[1]

    check("filter on a boolean", agg(["count"], filter_=["=", field("Commandes", "Payee"), True]) == [[2]])
    months = agg(["sum", field("Commandes", "Montant_HT")], field("Commandes", "Date_commande", {"temporal-unit": "month"}))
    check("group by month", [str(m)[:7] for m, _ in months] == ["None", "2025-12", "2026-01", "2026-02"]
          or [str(m)[:7] for m, _ in months if m] == ["2025-12", "2026-01", "2026-02"], months)
    check("filter on a date range",
          agg(["count"], filter_=["between", field("Commandes", "Date_commande"), "2026-01-01", "2026-12-31"]) == [[2]])
    check("filter on a day of a date-time",
          agg(["count"], filter_=["=", field("Commandes", "Cree_le", {"temporal-unit": "day"}), "2026-01-01"]) == [[1]])
    segments = agg(["count"], ["field", fid("Clients", "Segment"), {"source-field": fid("Commandes", "Client")}])
    check("group by a column of the referenced table", sorted(map(tuple, segments))
          == [("Grand compte", 1), ("PME", 2), ("Public", 1)], segments)
    joined = rows({"type": "query", "query": {
        "source-table": C,
        "joins": [{"alias": "P", "source-table": T["Produits"]["id"], "fields": "all",
                   "condition": ["=", field("Commandes", "Produit"), ["field", fid("Produits", "id"), {"join-alias": "P"}]]}],
        "aggregation": [["sum", ["field", fid("Produits", "Prix_unitaire"), {"join-alias": "P"}]]]}})[1]
    check("explicit join", joined == [[1200.5 + 300 + 99.99]], joined)
    # owners get the query builder only: native SQL is checked as the Metabase administrator
    status, r = lab.mb_admin("POST", "/api/dataset", {"database": db, "type": "native", "native": {"query":
                             "select Date_commande, Cree_le, Payee from Commandes"
                             " where Date_commande >= '2026-01-01' order by id"}})
    native = r["data"]["rows"] if status == 202 and not r.get("error") else [[str(r)[:300], None, None]]
    check("native SQL: real dates and booleans", [str(r[0])[:10] for r in native] == ["2026-01-15", "2026-02-03"]
          and [r[2] for r in native] == [True, False], native)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
