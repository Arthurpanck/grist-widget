#!/usr/bin/env python3
"""Kubernetes bench: documents for the people who try the integration by hand.

    . tests/cluster/env.sh && python3 tests/cluster/seed_users.py

camille.martin gets "Suivi des ventes" (scripts/seed_demo.py), thomas.petit "Plan de formation 2026"; lea.bernard
owns nothing. References show a name, as when the columns are set up in Grist's interface.
"""
import datetime as dt
import os
import random
import sys
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import lab  # noqa: E402


def show_names(user, doc, shown):
    """{(table, reference column): shown column of the target table}"""
    status, r = lab.grist(user, "GET", f"/api/docs/{doc}/sql?q=" + urllib.parse.quote(
        "select c.id, t.tableId, c.colId, c.type from _grist_Tables_column c join _grist_Tables t on t.id = c.parentId"))
    cols = {(x["fields"]["tableId"], x["fields"]["colId"]): x["fields"] for x in r["records"]}
    actions = []
    for (table, col), target_col in shown.items():
        ref = cols[(table, col)]
        target = ref["type"].split(":", 1)[1]
        actions += [["UpdateRecord", "_grist_Tables_column", ref["id"], {"visibleCol": cols[(target, target_col)]["id"]}],
                    ["SetDisplayFormula", table, None, ref["id"], f"${col}.{target_col}"]]
    status, r = lab.grist(user, "POST", f"/api/docs/{doc}/apply", actions)
    assert status == 200, r


def ventes(user):
    doc = lab.seed(user, "Suivi des ventes")
    show_names(user, doc, {("Commandes", "Client"): "Nom", ("Commandes", "Produit"): "Libelle"})
    return doc


def formations(user):
    status, workspaces = lab.grist(user, "GET", "/api/orgs/current/workspaces")
    status, doc = lab.grist(user, "POST", f"/api/workspaces/{workspaces[0]['id']}/docs", {"name": "Plan de formation 2026"})
    assert status == 200, doc
    choice = lambda *c: '{"choices": %s}' % str(list(c)).replace("'", '"')  # noqa: E731
    col = lambda cid, label, type_, **more: {"id": cid, "fields": {"label": label, "type": type_, **more}}  # noqa: E731
    status, r = lab.grist(user, "POST", f"/api/docs/{doc}/tables", {"tables": [
        {"id": "Agents", "columns": [
            col("Nom", "Nom", "Text"),
            col("Service", "Service", "Choice", widgetOptions=choice("Finances", "RH", "Voirie", "Numérique", "Culture")),
            col("Site", "Site", "Text"),
            col("Date_entree", "Date d'entrée", "Date"),
            col("Cadre", "Cadre", "Bool")]},
        {"id": "Formations", "columns": [
            col("Intitule", "Intitulé", "Text"),
            col("Domaine", "Domaine", "Choice", widgetOptions=choice("Sécurité", "Management", "Bureautique", "Métier")),
            col("Duree_h", "Durée (h)", "Int"),
            col("Cout", "Coût", "Numeric", widgetOptions='{"numMode": "currency", "currency": "EUR"}'),
            col("Obligatoire", "Obligatoire", "Bool")]},
        {"id": "Inscriptions", "columns": [
            col("Agent", "Agent", "Ref:Agents"),
            col("Formation", "Formation", "Ref:Formations"),
            col("Date_session", "Date de session", "Date"),
            col("Statut", "Statut", "Choice", widgetOptions=choice("Demandée", "Validée", "Réalisée", "Refusée")),
            col("Present", "Présent", "Bool"),
            col("Note", "Note de satisfaction", "Int"),
            col("Cout_formation", "Coût de la formation", "Numeric", isFormula=True, formula="$Formation.Cout",
                widgetOptions='{"numMode": "currency", "currency": "EUR"}')]}]})
    assert status == 200, r
    rnd = random.Random(7)
    day = lambda d: int(dt.datetime(d.year, d.month, d.day, tzinfo=dt.timezone.utc).timestamp())  # noqa: E731
    add = lambda table, rows: lab.grist(user, "POST", f"/api/docs/{doc}/tables/{table}/records",  # noqa: E731
                                        {"records": [{"fields": row} for row in rows]})
    services = ["Finances", "RH", "Voirie", "Numérique", "Culture"]
    add("Agents", [{"Nom": f"{p} {n}", "Service": rnd.choice(services), "Site": rnd.choice(["Hôtel de ville", "Centre technique", "Annexe Nord"]),
                    "Date_entree": day(dt.date(2008, 1, 1) + dt.timedelta(days=rnd.randint(0, 6200))), "Cadre": rnd.random() < 0.25}
                   for p, n in zip(["Anne", "Bruno", "Chloé", "David", "Emma", "Farid", "Gaëlle", "Hugo", "Inès", "Julien", "Karima",
                                    "Louis", "Manon", "Nadia", "Olivier", "Pauline", "Quentin", "Rose", "Samir", "Théo", "Ugo",
                                    "Valérie", "William", "Yasmine", "Zoé"] * 2,
                                   ["Morel", "Girard", "Roux", "Fournier", "Lambert", "Bonnet", "Dupuis", "Mercier", "Blanc", "Garnier"] * 5)][:40])
    formations = [("Sécurité incendie", "Sécurité", 7, 180, True), ("Habilitation électrique", "Sécurité", 14, 420, True),
                  ("Manager une équipe", "Management", 21, 1350, False), ("Conduite d'entretien", "Management", 7, 480, False),
                  ("Tableur avancé", "Bureautique", 14, 390, False), ("Grist : prise en main", "Bureautique", 7, 0, False),
                  ("Marchés publics", "Métier", 21, 990, False), ("Comptabilité M57", "Métier", 14, 760, False)]
    add("Formations", [dict(zip(["Intitule", "Domaine", "Duree_h", "Cout", "Obligatoire"], f)) for f in formations])
    rows = []
    for _ in range(260):
        d = dt.date(2025, 9, 1) + dt.timedelta(days=rnd.randint(0, 460))
        statut = rnd.choices(["Demandée", "Validée", "Réalisée", "Refusée"], [2, 3, 6, 1])[0]
        done = statut == "Réalisée"
        rows.append({"Agent": rnd.randint(1, 40), "Formation": rnd.randint(1, 8), "Date_session": day(d), "Statut": statut,
                     "Present": done and rnd.random() < 0.9, "Note": rnd.randint(2, 5) if done else None})
    add("Inscriptions", rows)
    show_names(user, doc, {("Inscriptions", "Agent"): "Nom", ("Inscriptions", "Formation"): "Intitule"})
    lab.grist(user, "POST", f"/api/docs/{doc}/apply", [["RemoveTable", "Table1"]])
    return doc


if __name__ == "__main__":
    print("Suivi des ventes:", ventes("camille.martin"))
    print("Plan de formation 2026:", formations("thomas.petit"))
