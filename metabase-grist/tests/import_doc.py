#!/usr/bin/env python3
"""Create, as a test user, a Grist document that exercises every column type and the awkward cases of an import
into Metabase. Prints the document id.

    python3 tests/import_doc.py alice "Import complet"
"""
import datetime as dt
import sys

import lab


def ts(y, m, d, hh=0, mm=0):
    return int(dt.datetime(y, m, d, hh, mm, tzinfo=dt.timezone.utc).timestamp())


def create(user, title):
    status, workspaces = lab.grist(user, "GET", "/api/orgs/current/workspaces")
    ws = next(w["id"] for w in workspaces if w["name"] == "Home")
    status, doc = lab.grist(user, "POST", f"/api/workspaces/{ws}/docs", {"name": title})
    assert status == 200, doc

    def apply(actions):
        status, r = lab.grist(user, "POST", f"/api/docs/{doc}/apply", actions)
        assert status == 200, r
        return r["retValues"]

    def col(type_, label=None, **more):
        fields = {"type": type_, **more}
        if label:
            fields["label"] = label
        return fields

    choice = lambda *choices: '{"choices": %s}' % str(list(choices)).replace("'", '"')
    tables = [
        {"id": "Clients", "columns": [
            {"id": "Nom", "fields": col("Text")},
            {"id": "Segment", "fields": col("Choice", widgetOptions=choice("PME", "Grand compte", "Public"))},
            {"id": "Ville", "fields": col("Text")},
            {"id": "Site_web", "fields": col("Text", widgetOptions='{"widget": "HyperLink"}')},
        ]},
        {"id": "Produits", "columns": [
            {"id": "Libelle", "fields": col("Text", "Libellé")},
            {"id": "Prix_unitaire", "fields": col("Numeric", "Prix unitaire",
                                                   widgetOptions='{"numMode": "currency", "currency": "EUR"}')},
            {"id": "Actif", "fields": col("Bool")},
        ]},
        {"id": "Commandes", "columns": [
            {"id": "Client", "fields": col("Ref:Clients")},
            {"id": "Produit", "fields": col("Ref:Produits")},
            {"id": "Quantite", "fields": col("Int", "Quantité")},
            {"id": "Remise", "fields": col("Numeric", widgetOptions='{"numMode": "percent"}')},
            {"id": "Date_commande", "fields": col("Date", "Date de commande")},
            {"id": "Cree_le", "fields": col("DateTime:Europe/Paris", "Créé le")},
            {"id": "Statut", "fields": col("Choice", widgetOptions=choice("Devis", "Payée", "Annulée"))},
            {"id": "Etiquettes", "fields": col("ChoiceList", "Étiquettes", widgetOptions=choice("Urgent", "Export", "B2B"))},
            {"id": "Produits_lies", "fields": col("RefList:Produits", "Produits liés")},
            {"id": "Payee", "fields": col("Bool", "Payée")},
            {"id": "Commentaire", "fields": col("Text")},
            {"id": "Justificatif", "fields": col("Attachments")},
            {"id": "Montant_HT", "fields": col("Numeric", "Montant HT", isFormula=True,
                                                formula="$Quantite * $Produit.Prix_unitaire * (1 - ($Remise or 0))")},
            {"id": "Ville_client", "fields": col("Any", "Ville du client", isFormula=True, formula="$Client.Ville")},
            {"id": "Ratio", "fields": col("Numeric", isFormula=True, formula="$Quantite / ($Quantite - 2)")},
            {"id": "Saisie_libre", "fields": col("Numeric", "Saisie libre")},
        ]},
    ]
    status, r = lab.grist(user, "POST", f"/api/docs/{doc}/tables", {"tables": tables})
    assert status == 200, r

    # What the Grist interface does when the user picks the column shown for a reference.
    status, r = lab.grist(user, "GET", f"/api/docs/{doc}/sql?q=" + lab.urllib.parse.quote(
        "select c.id, t.tableId, c.colId from _grist_Tables_column c join _grist_Tables t on t.id = c.parentId"))
    ref = {(x["fields"]["tableId"], x["fields"]["colId"]): x["fields"]["id"] for x in r["records"]}
    apply([["UpdateRecord", "_grist_Tables_column", ref[("Commandes", "Client")], {"visibleCol": ref[("Clients", "Nom")]}],
           ["SetDisplayFormula", "Commandes", None, ref[("Commandes", "Client")], "$Client.Nom"],
           ["UpdateRecord", "_grist_Tables_column", ref[("Commandes", "Produit")], {"visibleCol": ref[("Produits", "Libelle")]}],
           ["SetDisplayFormula", "Commandes", None, ref[("Commandes", "Produit")], "$Produit.Libelle"],
           ["UpdateRecord", "_grist_Tables_column", ref[("Commandes", "Produits_lies")],
            {"visibleCol": ref[("Produits", "Libelle")]}],
           ["SetDisplayFormula", "Commandes", None, ref[("Commandes", "Produits_lies")], "$Produits_lies.Libelle"]])

    def add(table, rows):
        status, r = lab.grist(user, "POST", f"/api/docs/{doc}/tables/{table}/records",
                              {"records": [{"fields": row} for row in rows]})
        assert status == 200, r

    add("Clients", [{"Nom": "Dupont SA", "Segment": "PME", "Ville": "Rennes", "Site_web": "https://dupont.example"},
                    {"Nom": "Région Bretagne", "Segment": "Public", "Ville": "Rennes"},
                    {"Nom": "L'Atelier d'Émile", "Segment": "Grand compte", "Ville": "Lyon"}])
    add("Produits", [{"Libelle": "Licence Pro", "Prix_unitaire": 1200.5, "Actif": True},
                     {"Libelle": "Support", "Prix_unitaire": 300, "Actif": True},
                     {"Libelle": "Ancienne offre", "Prix_unitaire": 99.99, "Actif": False}])
    add("Commandes", [
        {"Client": 1, "Produit": 1, "Quantite": 3, "Remise": 0.1, "Date_commande": ts(2026, 1, 15),
         "Cree_le": ts(2026, 1, 15, 19, 0), "Statut": "Payée", "Etiquettes": ["L", "Urgent", "B2B"],
         "Produits_lies": ["L", 2, 3], "Payee": True, "Commentaire": "Livraison\nen deux fois", "Saisie_libre": 12.5},
        {"Client": 2, "Produit": 2, "Quantite": 10, "Remise": 0, "Date_commande": ts(2026, 2, 3),
         "Cree_le": ts(2026, 2, 3, 23, 30), "Statut": "Devis", "Etiquettes": ["L", "Export"], "Payee": False,
         "Saisie_libre": "à confirmer"},
        # the row people really have: empty reference, empty dates, nothing ticked, a division by zero in Ratio
        {"Client": 3, "Produit": 0, "Quantite": 2, "Statut": "Annulée", "Saisie_libre": None},
        {"Client": 1, "Produit": 3, "Quantite": 1, "Remise": 0.25, "Date_commande": ts(2025, 12, 31),
         "Cree_le": ts(2025, 12, 31, 23, 30), "Statut": "Payée", "Payee": True, "Saisie_libre": 7},
    ])
    # A summary table (Grist "table de synthèse"), as the interface creates it.
    apply([["CreateViewSection", next(x["fields"]["id"] for x in lab.grist(user, "GET", f"/api/docs/{doc}/sql?q=" + lab.urllib.parse.quote(
        "select id from _grist_Tables where tableId = 'Commandes'"))[1]["records"]), 0, "record",
            [ref[("Commandes", "Statut")]], None]])
    return doc


if __name__ == "__main__":
    print(create(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else "Import complet"))


def attach(user, doc, megabytes):
    """Attach a file of that size to the first order. Grist stores attached files inside the document."""
    import os
    import urllib.request
    import uuid

    boundary = uuid.uuid4().hex
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="upload"; filename="justificatif.bin"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n").encode() \
        + os.urandom(int(megabytes * 2**20)) + f"\r\n--{boundary}--\r\n".encode()
    request = urllib.request.Request(f"{lab.GRIST}/api/docs/{doc}/attachments", data=body, method="POST",
                                     headers={"Content-Type": f"multipart/form-data; boundary={boundary}",
                                              "X-Requested-With": "XMLHttpRequest"})
    with lab.grist_opener(user).open(request, timeout=300) as resp:
        ids = lab.json.loads(resp.read())
    status, r = lab.grist(user, "PATCH", f"/api/docs/{doc}/tables/Commandes/records",
                          {"records": [{"id": 1, "fields": {"Justificatif": ["L", *ids]}}]})
    assert status == 200, r

