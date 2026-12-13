# Banc d'essai

Outils pour éprouver la chaîne Grist → service de synchronisation → Metabase sur la pile locale
(`docker compose`, voir le README du dossier parent). Ils supposent `GRIST_TEST_LOGIN=1` : à ne jamais activer en
production.

| Fichier | Rôle |
|---|---|
| `lab.py` | Agir comme un utilisateur donné sur Grist et sur Metabase (même e-mail des deux côtés) |
| `invariants.py` | Vérifier la propriété centrale : dans Metabase, chacun interroge exactement les documents dont Grist le dit propriétaire |
| `owners_test.py` | Comparer la requête SQL des propriétaires à la réponse de Grist ; à relancer après chaque montée de version de Grist |
| `import_doc.py`, `import_test.py` | Créer un document avec tous les types de colonnes et vérifier comment il arrive dans Metabase (tables, types, références, valeurs, présentation). Avec `--attachments 30`, le document reçoit d'abord 30 Mo de pièces jointes : le service doit le faire lire sans elles, et les mêmes vérifications doivent passer |
| `load_test.py` | Créer N documents d'un coup et mesurer le délai de publication et la durée d'un passage |

## Utilisateurs

`lab.py adduser <nom> <rôle d'équipe>` crée `<nom>@example.com` dans Grist (avec ce rôle dans l'espace d'équipe) et
dans Metabase. `admin` est propriétaire de l'équipe Grist et administrateur Metabase.

| Rôle d'équipe | Effet dans Grist |
|---|---|
| `owners` | propriétaire de tous les documents non privés de l'équipe |
| `editors` | peut créer des documents (il en devient propriétaire) et modifier ceux des autres |
| `viewers` | lit les documents non privés |
| `members` | membre sans accès par défaut : ne voit que ce qu'on lui partage |

## Aide-mémoire Grist (`lab.py grist <nom> MÉTHODE chemin [json]`)

| Action | Appel |
|---|---|
| Lister dossiers et documents, avec son rôle sur chacun | `GET /api/orgs/current/workspaces` |
| Créer un document | `POST /api/workspaces/<wsId>/docs` `{"name": "..."}` → renvoie l'identifiant |
| Créer un dossier | `POST /api/orgs/current/workspaces` `{"name": "..."}` |
| Renommer un document | `PATCH /api/docs/<doc>` `{"name": "..."}` |
| Déplacer un document | `PATCH /api/docs/<doc>/move` `{"workspace": <wsId>}` |
| Mettre à la corbeille / restaurer | `POST /api/docs/<doc>/remove` / `POST /api/docs/<doc>/unremove` |
| Supprimer définitivement | `DELETE /api/docs/<doc>` |
| Voir les accès d'un document | `GET /api/docs/<doc>/access` |
| Partager | `PATCH /api/docs/<doc>/access` `{"delta": {"users": {"bob@example.com": "owners"}}}` (`editors`, `viewers`, `null` pour retirer) |
| Rendre privé (couper l'héritage de l'équipe) | `PATCH /api/docs/<doc>/access` `{"delta": {"maxInheritedRole": null}}` (`"owners"` pour rétablir, `"editors"`/`"viewers"` pour limiter) |
| Accès d'un dossier / de l'équipe | `PATCH /api/workspaces/<wsId>/access`, `PATCH /api/orgs/current/access` (même forme) |
| Tables | `GET/POST /api/docs/<doc>/tables` `{"tables": [{"id": "T", "columns": [{"id": "A", "fields": {"type": "Text"}}]}]}` |
| Colonnes | `GET/POST/PATCH /api/docs/<doc>/tables/<T>/columns` ; `DELETE /api/docs/<doc>/tables/<T>/columns/<col>` |
| Lignes | `GET/POST/PATCH /api/docs/<doc>/tables/<T>/records` `{"records": [{"fields": {"A": "x"}}]}` |
| Actions brutes (renommer une table, règles d'accès…) | `POST /api/docs/<doc>/apply` `[["RenameTable", "T", "U"]]` |
| SQL en lecture | `GET /api/docs/<doc>/sql?q=select%20count(*)%20from%20T` |

Types de colonnes : `Text`, `Numeric`, `Int`, `Bool`, `Date`, `DateTime:Europe/Paris`, `Choice`, `ChoiceList`,
`Ref:<Table>`, `RefList:<Table>`, `Attachments`, `Any`. Dans l'API Grist, les dates sont des secondes Unix.

Le compte de service est `metabase-service@example.com` (propriétaire de l'équipe).

## Aide-mémoire Metabase (`lab.py mb <nom> MÉTHODE chemin [json]`)

| Action | Appel |
|---|---|
| Qui suis-je, mes groupes | `GET /api/user/current` |
| Bases visibles | `GET /api/database` ; avec les tables : `GET /api/database?include=tables` |
| Tables et champs d'une base | `GET /api/database/<id>/metadata` |
| Requête par le générateur | `POST /api/dataset` `{"database": <id>, "type": "query", "query": {"source-table": <tableId>, "limit": 5}}` |
| Agrégat | `... "query": {"source-table": <tableId>, "aggregation": [["count"]], "breakout": [["field", <fieldId>, null]]}` |
| SQL natif (refusé par défaut) | `POST /api/dataset` `{"database": <id>, "type": "native", "native": {"query": "select 1"}}` |
| Enregistrer une question | `POST /api/card` `{"name": "...", "dataset_query": {...}, "display": "table", "visualization_settings": {}, "collection_id": null}` |
| Exécuter une question | `POST /api/card/<id>/query` |
| Collections | `GET /api/collection` ; `GET /api/collection/<id>/items` |
| Tableau de bord | `POST /api/dashboard` `{"name": "..."}` ; `GET /api/dashboard/<id>` |
| Recherche | `GET /api/search?q=...` |

## Ce que fait le service, et en combien de temps

Toutes les `SYNC_INTERVAL_SECONDS` (15 s sur ce banc), le service aligne Metabase sur Grist :
`lab.py sync-status` montre son dernier passage. Un document créé, partagé ou retiré dans Grist est donc reflété
dans Metabase au passage suivant ; les données elles-mêmes sont relues quand le document a changé (vérifié au plus toutes les `REFRESH_SECONDS`, 30 s).

`python3 tests/invariants.py --wait 90` rejoue le contrôle complet pour tous les utilisateurs du banc.
