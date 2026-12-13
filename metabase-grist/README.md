# Grist → Metabase : connecteur, publication automatique et bilan d'intégration

Ce dossier contient un pilote Metabase pour **Grist**, un service qui publie automatiquement les documents d'un
espace d'équipe Grist dans Metabase pour leurs seuls propriétaires, une pile `docker compose` de démonstration, des
manifestes OpenShift et le bilan des tests (Grist `latest` et Metabase v0.65.7.3, décembre 2026).

![Tableau de bord Metabase alimenté par un document Grist](docs/dashboard.png)

## TL;DR

| Question | Réponse |
|---|---|
| Existe-t-il un connecteur open source Grist ↔ Metabase ? | **Non.** Rien sur GitHub. Le forum Grist conseille de pointer le pilote SQLite de Metabase sur le fichier `.grist`. |
| Est-ce que le pilote SQLite natif de Metabase marche sur un `.grist` ? | **Ça se connecte en 5 minutes, mais ce n'est pas exploitable en prod** (voir plus bas). |
| Faut-il beaucoup de code pour bien le faire ? | **Non** : environ 650 lignes de Clojure pour le pilote, sans aucune chaîne de build (le `.jar` n'est qu'un zip du source), et environ 750 lignes de Python pour le service de publication. |
| Un utilisateur non admin peut-il exploiter ses documents Grist dans Metabase ? | **Oui, sans rien faire** : le service publie chaque document de l'espace d'équipe pour ses propriétaires Grist (§3). Metabase open source ne permet pas à un non-admin d'ajouter lui-même une source. |
| Difficulté en prod sur OpenShift | **Moyenne** : rien de bloquant, mais un pilote communautaire à maintenir au rythme de Metabase et un petit service de plus à exploiter. |

## 1. La voie native (pilote SQLite intégré à Metabase)

Un document Grist est un fichier SQLite (`/persist/docs/<docId>.grist`). Il suffit de monter le volume de Grist dans
Metabase et d'ajouter une base « SQLite » qui pointe sur le fichier. Testé, ça se connecte, mais :

| Problème constaté | Gravité |
|---|---|
| **Les écritures Grist échouent** (`SQLITE_BUSY: database is locked`) pendant qu'une requête Metabase lit le fichier. Les utilisateurs Grist voient des erreurs. | Bloquant |
| **Les dates sont fausses** : Grist stocke des secondes Unix dans des colonnes déclarées `DATE`, que sqlite-jdbc lit comme des millisecondes (`2025-12-15` devient `1970-01-21`). Regrouper par mois ou par année renvoie `NULL`. Metabase refuse toute coercion sur ces colonnes. | Bloquant pour la dataviz |
| Les colonnes `DateTime` et les formules `Any` sont typées `BLOB` (`type/*`) et sont inutilisables dans l'éditeur graphique. | Fort |
| 32 tables internes `_grist_*` / `_gristsys_*` s'affichent à côté des tables métier. | Gênant |
| Les références (`Ref:`) ne sont pas des clés étrangères, donc aucune jointure automatique n'est proposée. | Gênant |
| Il faut un volume partagé entre les pods Grist et Metabase : PVC RWX, ou RWO sur le même nœud. Avec le stockage S3 de Grist, le fichier local n'est qu'un cache. | Fort sur OpenShift |
| L'interface ne propose pas l'option lecture seule. Avec `MB_WRITABLE_PATHS` restreint, l'ajout ne passe que par l'API (`"read-only?": true`). | Mineur |

## 2. Le connecteur `grist` (ce dossier)

Il s'agit d'un pilote Metabase qui hérite du pilote SQLite intégré (`driver/src/metabase/driver/grist.clj`) :

- **Il ne lit jamais le document vivant.** Il travaille sur un instantané local. Quand une requête arrive et que
  la dernière vérification date de plus de `refresh-seconds` (30 s), le pilote demande à Grist la date de dernière
  modification du document (un appel léger, qui n'ouvre pas le document) et ne retélécharge que si elle a changé.
  Un document que personne ne modifie n'est donc pas retéléchargé, sauf une fois par heure par précaution.
  Le téléchargement ne fait pas non plus ouvrir le document par Grist (il ne le charge pas en mémoire), parce que
  le compte de service est propriétaire : Grist copie alors le fichier tel quel. Voir « Ce que le connecteur coûte
  à Grist » au §6.
  L'instantané est obtenu de l'une de deux façons :
  - **Mode API** (par défaut) : `GET /api/docs/:docId/download?nohistory=true` avec la clé API d'un compte
    Grist. Il n'y a aucun volume partagé, cela fonctionne avec le stockage S3 de Grist et cela traverse le réseau
    du cluster.
  - **Mode « règles Grist »** (case *Appliquer les règles d'accès Grist de ce compte*) : la copie est reconstruite
    depuis l'API `/records`, que Grist filtre avec les règles du compte de la clé (lignes, colonnes, tables). La
    base Metabase ne contient alors que ce que ce compte voit dans Grist (voir [SECURITE.md](SECURITE.md) §6).
- Les instantanés non relus depuis 24 h (`MB_GRIST_CACHE_MAX_AGE_HOURS`) sont supprimés du cache.
- Chaque requête ouvre sa propre connexion SQLite sur l'instantané courant, ce qui rend visible tout de suite un
  instantané qui vient d'être rafraîchi.
- **Metabase ne lit pas le fichier `.grist` tel quel.** Ce fichier est le stockage de travail de Grist, pas une
  base faite pour être interrogée. À chaque rafraîchissement, le pilote en tire une base SQLite ordinaire, et c'est
  elle que Metabase lit, y compris en SQL natif :

  | Dans Grist | Dans Metabase |
  |---|---|
  | Tables de l'utilisateur | Tables, sous leur identifiant Grist |
  | Tables internes (`_grist_*`, `_gristsys_*`), tables de synthèse, table `Table1` vide jamais touchée | Absentes |
  | Colonnes techniques (`manualSort`, `gristHelper_*`) | Absentes |
  | `Text`, `Choice` | Texte (`Choice` : catégorie) |
  | `Numeric`, `Int` | Nombre décimal, entier. Un texte saisi dans une colonne numérique devient vide |
  | `Bool` | Booléen (vrai / faux) |
  | `Date` | Date |
  | `DateTime` | Date et heure, dans le fuseau de la colonne (à défaut celui du document) |
  | `Ref:Table` | Entier avec clé étrangère vers `Table.id` ; une référence vide est vide (et non `0`) |
  | `ChoiceList` | Texte « a, b » |
  | `RefList:Table` | Texte des valeurs de la colonne que Grist affiche pour la référence (« Support, Formation ») |
  | `Attachments` (pièces jointes) | Absente |
  | Formule sans type (`Any`) | Nombre si elle ne contient que des nombres, sinon texte |
  | Cellule en erreur (`#DIV/0!`…) | Vide |

- **Les références sont des jointures.** Grâce aux clés étrangères, l'éditeur graphique propose les colonnes de la
  table liée (« Client → Segment ») et pré-remplit la condition à l'étape *Joindre des données*
  (`Commandes.Client = Clients.ID`), dans les deux sens.
- La description de chaque colonne reprend son libellé, sa description Grist et sa formule
  (« Montant HT — Formule : $Quantite * … »).
- Les protections du pilote SQLite sont conservées : lecture seule, `ATTACH` interdit, extensions interdites,
  `MB_READABLE_PATHS`.

Un administrateur Metabase peut toujours ajouter un document à la main (*Ajouter une base de données* → **Grist**),
mais l'usage normal passe par le service de publication du §3.

![Formulaire de connexion](docs/connexion.png)

### Tests réalisés (tous verts)

`scripts/smoke_test.py` rejoue la liste suivante. Relancez-le avant chaque montée de version de Metabase.

- La synchronisation donne 4 tables métier au lieu de 36, les clés étrangères sont créées et les dates sont des dates.
- Commandes par année, mois et trimestre ; filtre sur une période de `DateTime` ; délai moyen entre deux dates
  (`datetime-diff`).
- Chiffre d'affaires par segment client et par produit, par jointure implicite via les références.
- Le SQL natif renvoie de vraies dates.
- Fraîcheur : une modification dans Grist est visible dans Metabase en moins d'une minute (33 s mesurées), et
  un document inchangé interrogé pendant 2 minutes n'est pas retéléchargé.
- Une requête Metabase de 6 s n'empêche plus les écritures Grist (aucun `SQLITE_BUSY`).
- Les ajouts de colonnes remontent à la synchronisation suivante.
- Une `DateTime` de 20:00 à Paris s'affiche 20:00 (et non 19:00 UTC) ; les colonnes `Date` ne sont pas décalées.
- Contraintes OpenShift simulées (UID aléatoire, GID 0, capacités supprimées, `no-new-privileges`) : Grist et
  Metabase plus le pilote fonctionnent de bout en bout en mode API.

## 3. Publication automatique : `grist-metabase-sync`

Dans Metabase open source, seul un administrateur peut ajouter une source de données, et les droits se règlent par
groupe. Le service `sync/grist_metabase_sync.py` fait ces deux gestes à la place des utilisateurs.

**Ce que voit l'utilisateur.** Rien à faire : il crée ou possède un document dans l'espace d'équipe Grist, il ouvre
Metabase, et le document figure dans *Bases de données* sous le nom « Dossier / Document ». Lui seul (avec les
autres propriétaires du document) le voit. S'il rend le document privé dans Grist, il disparaît de Metabase.

**Ce que fait le service**, à chaque passage (toutes les `SYNC_INTERVAL_SECONDS`, 60 s par défaut) :

1. Il liste les documents de l'espace d'équipe avec un **compte de service Grist, propriétaire de l'équipe**
   (API REST). Ce rôle lui permet de télécharger aussi les documents dont les règles d'accès brident les lecteurs.
2. Il lit qui en est propriétaire dans la base PostgreSQL de Grist, avec un rôle en lecture seule limité à cinq
   tables (`sync/grist-db-role.sql`), sans accès aux clés API ni aux noms de documents. Grist range l'héritage
   équipe → dossier → document sous forme de groupes emboîtés : la requête suit cette chaîne.
3. Il aligne Metabase : une base (pilote `grist`) et un groupe par document ; la base est fermée à tous les autres
   groupes ; les membres du groupe sont les utilisateurs Metabase dont l'e-mail est celui d'un propriétaire.

Le service ne garde aucun état : il compare Grist et Metabase et applique l'écart. On peut l'arrêter, le relancer
ou le lancer deux fois sans dommage.

| Garantie | Comment |
|---|---|
| Un droit retiré dans Grist est retiré dans Metabase au passage suivant | Les retraits sont appliqués avant les ajouts |
| Une base neuve n'est jamais lisible par tous | Metabase ouvre toute nouvelle base au groupe « Tous les utilisateurs ». Le service la crée « en attente » (le pilote sert alors un document vide), la ferme, **relit** les permissions, puis seulement la libère |
| Une question enregistrée ne publie pas le document | Metabase montre une question à quiconque lit sa collection, quels que soient ses droits sur la base. Le service retire au groupe « Tous les utilisateurs » l'accès aux collections partagées (`SHARED_COLLECTIONS=closed`) ; chacun garde sa collection personnelle |
| Une panne ne donne aucun droit | Si Grist, sa base ou Metabase ne répondent pas, le passage s'arrête sans rien modifier |
| Un document devenu illisible n'est pas supprimé tout de suite | Son groupe est vidé et la base renommée « [inaccessible depuis …] » ; elle est supprimée après `ORPHAN_DELETE_AFTER_DAYS` (30) jours, car supprimer une base supprime les questions construites dessus |
| Pas de SQL libre par défaut | Générateur de requêtes seulement ; `ALLOW_NATIVE_SQL=true` l'ouvre aux propriétaires sur leurs documents |

Autres comportements :

- une base n'est créée que lorsqu'un propriétaire du document a un compte Metabase (première connexion faite) ;
- le nom de la base suit le nom du document et du dossier ;
- le service reporte dans Metabase la présentation choisie dans Grist : les libellés de colonnes
  (« Date de commande ») deviennent les noms d'affichage ; une référence s'affiche par la colonne que Grist montre
  (le nom du client plutôt que son numéro) ; les formats monétaire et pourcentage sont repris. Ce qu'un
  administrateur règle ensuite à la main dans Metabase est conservé. Le service lit ces réglages dans une copie
  du document sans ses lignes (quelques centaines de ko, même pour un gros document), sans le faire ouvrir par
  Grist ;
- Metabase relit la structure de chaque base une fois par jour, à une heure répartie selon le document ; quand un
  document est modifié, le service demande une relecture, au plus une par document toutes les
  `SCHEMA_SYNC_MIN_SECONDS` (60) et cinq par passage ;
- `DATABASE_NAME` change le nom des bases (par défaut `{workspace} / {document}`, par exemple
  `Grist · {document}`) ; chaque base porte une description qui dit que c'est un document Grist, visible par ses
  propriétaires ;
- au plus 20 bases sont créées par passage, pour qu'un passage reste court et qu'un retrait n'attende jamais
  longtemps ;
- les groupes créés par le service n'ont aucun droit sur les bases ajoutées à la main par un administrateur ;
- `OWNERS=direct` limite la publication aux propriétaires nommés sur le document, sans les propriétaires de
  l'équipe ou du dossier ;
- `/healthz` et `/status` exposent l'état du dernier passage.

**Qui lit quoi, au final.** Les propriétaires Grist d'un document, et les **administrateurs Metabase**, qui voient
toutes les bases : ils doivent être aussi peu nombreux et aussi dignes de confiance que les propriétaires de
l'équipe Grist.

## 4. Lancer la démo

```bash
./driver/build.sh
```

```bash
docker compose up -d
```

```bash
python3 scripts/bootstrap_demo.py
```

```bash
docker compose --profile sync up -d sync
```

Dans l'ordre : le pilote (`plugins/grist.metabase-driver.jar`), puis Grist (:8484) et Metabase (:3000) avec leurs
bases PostgreSQL, puis les comptes et secrets (compte de service Grist, rôle PostgreSQL en lecture seule, admin et clé
API Metabase, écrits dans `.env`), enfin le service.

Si Docker Hub vous limite (erreur 429), préfixez les commandes `docker compose` par
`GRIST_IMAGE=mirror.gcr.io/gristlabs/grist:latest METABASE_IMAGE=mirror.gcr.io/metabase/metabase:v0.65.7.3 POSTGRES_IMAGE=mirror.gcr.io/library/postgres:16-alpine`.

La pile de démo active `GRIST_TEST_LOGIN`, qui permet de se connecter à Grist sous n'importe quel nom : à ne jamais
reprendre en production. `tests/lab.py` s'en sert pour créer des utilisateurs d'essai dans les deux applications
(voir [tests/README.md](tests/README.md)) :

```bash
python3 tests/lab.py adduser alice editors
```

```bash
python3 tests/lab.py seed alice "Ventes 2026"
```

Connectez-vous ensuite à Metabase (`alice@example.com` / `Lab-alice-2026!`) : la base « Home / Ventes 2026 »
apparaît en moins d'une minute.

## 5. OpenShift

`openshift/metabase-grist.yaml` contient le Deployment Metabase avec le pilote, son Service et sa Route, le
Deployment du service de publication et les NetworkPolicy. Rien ne demande de SCC particulier :

- le pilote est livré par une ConfigMap (`oc create configmap metabase-grist-driver --from-file=plugins/grist.metabase-driver.jar`)
  et copié par un initContainer dans un `emptyDir`, car Metabase exige un dossier de plugins accessible en écriture ;
- les instantanés vont dans un `emptyDir` (`/grist-cache`) ; c'est un cache reconstruit après chaque redémarrage ;
- Grist est joint par son Service (`http://grist:8484`), sans volume partagé ;
- le service de publication tourne en un seul exemplaire, sans disque, système de fichiers en lecture seule ; son
  image se construit dans le cluster à partir du dossier `sync/` (commandes en tête du manifeste) ;
- la version de Metabase est épinglée (`v0.65.7.3`).

Préparation, une fois : créer dans Grist le compte de service et l'ajouter à l'équipe avec le rôle Propriétaire ;
indiquer à Metabase le seul Grist autorisé (`MB_GRIST_ALLOWED_URLS`) ; créer le
rôle PostgreSQL (`sync/grist-db-role.sql`) ; créer une clé API Metabase du groupe Administrateurs ; ranger ces trois
secrets dans le Secret `metabase-grist`.

Deux réglages rendent Metabase plus lisible pour les utilisateurs (constatés lors des essais du §6) :

- *Admin → Paramètres → Localisation* : format de date « 15 décembre, 2025 », heure sur 24 h, séparateurs de
  nombres français. Par défaut Metabase affiche « décembre 15, 2025, 8:00 PM », même en français ;
- prévenir les utilisateurs de la règle de publication, que Metabase n'explique nulle part : « Vous trouvez dans
  Metabase, menu *Données → Bases de données*, les documents Grist dont vous êtes **propriétaire**. Pour qu'un
  collègue voie un document, ajoutez-le comme propriétaire dans Grist. Un nouveau document apparaît en une
  minute environ. »

### Pièces jointes : les sortir des documents, côté Grist

Grist range par défaut les fichiers joints dans le document lui-même. Metabase ne les conserve ni ne les affiche,
mais ils voyagent alors avec le fichier à chaque téléchargement. Le connecteur ne s'en occupe pas : c'est Grist
qui les range ailleurs, avec son stockage externe des pièces jointes. Un document réglé ainsi se télécharge
léger, sans rien changer au connecteur.

1. **Le stockage.** Grist utilise pour cela le stockage objet (S3, MinIO) déjà configuré pour les versions des
   documents ; `GRIST_EXTERNAL_ATTACHMENTS_MODE` doit rester à sa valeur par défaut, `snapshots`.
2. **Le réglage est propre à chaque document** (dans les paramètres du document : choisir le stockage externe
   des pièces jointes, puis lancer le transfert des fichiers existants). Grist n'a pas de réglage global. Pour l'appliquer à tout
   l'espace d'équipe, `scripts/externalize_attachments.py` le fait document par document avec la clé d'un
   propriétaire : sans `--apply` il indique seulement où chaque document range ses fichiers, `--doc ID` le limite à
   un document pour un premier essai. Il peut être relancé à tout moment, par exemple chaque mois pour les
   documents créés entre-temps. Il ne fait pas partie du connecteur, qui reste en lecture seule sur Grist.
3. **Un plafond pour les nouveaux documents.** `GRIST_MAX_INTERNAL_ATTACHMENTS_BYTES`, sur le serveur Grist,
   refuse qu'un document resté en stockage interne dépasse ce poids de fichiers joints : son propriétaire doit
   alors passer en stockage externe. À partir de 50 Mo (`GRIST_ATTACHMENTS_THRESHOLD_MB`), Grist le lui recommande
   de lui-même.

À voir avec l'équipe qui exploite Grist : un document n'emporte plus ses fichiers dans son `.grist`, donc les
sauvegardes doivent inclure le stockage objet. Grist ouvre chaque document que le script traite (deux à trois
minutes en mémoire) : lancez-le hors des heures chargées, avec sa pause de 20 s entre deux documents.

Essayé sur le banc avec Grist 1.7.22 et son stockage de test (pas un vrai S3) : un document portant 15 Mo de
fichiers joints passe de 15,9 Mo à 0,17 Mo au téléchargement ; un fichier ajouté ensuite va directement dehors ;
les fichiers déplacés restent lisibles depuis Grist ; une seconde exécution du script ne change rien.

Essayé aussi avec Grist en stockage objet (mode `snapshots`, celui de la cible), sur un serveur S3 simulé : un
document portant 10 Mo de fichiers passe de 10,7 Mo à 0,18 Mo, les deux fichiers sont dans le bucket sous
`docs/attachments/<document>/`, Grist les sert toujours et Metabase lit le document. Un vrai S3 reste à essayer.

## 6. Essais du service

Banc local : Grist (espace d'équipe, base PostgreSQL), Metabase v0.65.7.3, le service en conteneur avec un passage
toutes les 15 s, une dizaine d'utilisateurs d'essai de rôles variés. `tests/README.md` décrit les outils.

**Vérificateur d'invariants** (`tests/invariants.py`). Il demande à Grist, utilisateur par utilisateur, de quels
documents chacun est propriétaire, puis vérifie dans Metabase, avec la session de chacun, qu'il voit exactement
ceux-là. Il a tourné en continu pendant les essais ci-dessous : une quarantaine de tours, **aucun accès indu**.
Seul écart durable relevé : un document auquel sa propriétaire a ajouté une règle d'accès reste listé chez elle,
mais ses requêtes échouent (voir plus bas).

**Agents testeurs.** Six agents (modèles Haiku) ont joué chacun un rôle, en parallèle, sans connaître le code :

| Rôle | Ce qu'il a fait | Résultat |
|---|---|---|
| Attaquant (2 comptes sans droits), 1re vague | ~110 appels à l'API Metabase : listes, métadonnées, requêtes, exports, questions, droits, clés | Tous les accès directs refusés. **Une fuite trouvée** : les questions enregistrées par un propriétaire dans « Nos analyses » étaient lisibles par tous. Corrigée (voir plus bas) |
| Constructrice | 6 documents : nom avec accents, apostrophes, `/` et émoji ; nom de 191 caractères ; 2 000 lignes ; tous les types de colonnes ; document vide | Tous publiés en 1 à 3 min ; comptes et sommes identiques à Grist ; renommage suivi. **Défaut trouvé** : une table ajoutée après coup n'apparaissait pas. Corrigé |
| Analyste | Requêtes, questions, tableau de bord, 30 insertions et des modifications pendant les lectures, passage en privé puis retour | 23 sommes mensuelles et 5 sommes par région identiques à Grist ; données à jour après 75 s ; accès coupé en moins de 45 s au passage en privé, sans donnée périmée servie |
| Droits d'équipe | Changements de rôle d'équipe, dossier privé, déplacement de documents entre dossiers, renommage de dossier, 8 documents créés d'un coup puis 4 supprimés | Metabase a suivi Grist à chaque étape ; aucun écart |
| Partages | Lecteur → éditeur → propriétaire → retiré ; document privé ; corbeille, restauration, suppression ; propriétaire d'un dossier ; six bascules de droits coup sur coup | Seuls les propriétaires ont lu, à chaque étape. Un retard d'affichage signalé une fois, non reproduit (retrait mesuré : 16 s) |
| Attaquant, 2e vague, après corrections | ~100 appels, dont les questions et tableaux de bord rangés dans la collection personnelle d'un propriétaire, la recherche, l'historique, les abonnements, l'élévation de droits | Aucune fuite. Un seul des deux comptes a tout déroulé ; j'ai rejoué les points clés avec l'autre (403 partout) |

**Ce que les essais ont cassé, et la correction :**

| Constat | Correction | Vérifié |
|---|---|---|
| Une question enregistrée dans une collection partagée montre ses lignes à des non-propriétaires (Metabase ne vérifie que le droit sur la collection) | Le service retire au groupe « Tous les utilisateurs » l'accès aux collections partagées | Les deux attaquants reçoivent 403 sur les questions et voient une collection racine vide |
| Une table ou une colonne ajoutée dans Grist n'apparaît pas avant la nuit | Le service demande une relecture quand le document a changé, y compris après son propre redémarrage ; le pilote revérifie alors le document, quel que soit l'âge de sa copie | Colonne visible en 90 s sur le cluster d'essai |
| Avec une copie relue toutes les 5 min, une modification mettait jusqu'à 281 s à apparaître, et une nouvelle colonne plus de 5 min | Le pilote demande à Grist si le document a changé avant de le retélécharger, ce qui permet de vérifier toutes les 30 s | 28 à 51 s pour une valeur (4 essais) |
| Une `DateTime` de 20:00 (Paris) s'affichait 19:00 | Conversion dans le fuseau de la colonne Grist | 20:00 affiché, regroupement par heure juste |
| Créer une base « en attente » faisait échouer l'appel Metabase alors que la base était créée | Le pilote sert un document vide pendant l'attente | Création, fermeture, libération en un passage |

**Autres vérifications faites à la main :**

- Propriétaires lus dans PostgreSQL contre réponse de Grist : 16 documents, 0 écart (`tests/owners_test.py`).
- Document rendu privé, propriétaire ajouté puis rétrogradé, renommé, mis à la corbeille : chaque changement
  appliqué au passage suivant.
- Document dont une règle cache une table aux non-propriétaires (compte de service propriétaire de l'équipe) :
  publié en 15 s sans aucun réglage ; sa propriétaire et un propriétaire de l'équipe lisent la table dans
  Metabase ; un éditeur du document, à qui Grist la refuse, reçoit 403 dans Metabase aussi.
- Même document avec un compte de service simple lecteur (première version) : Grist refuse le téléchargement,
  Metabase répond « Grist a répondu 403 » et supprime sa copie.
- Détournement de la clé : un administrateur Metabase qui redirige une base vers un autre serveur y faisait
  envoyer la clé du compte de service (constaté). Avec `MB_GRIST_ALLOWED_URLS`, la modification est refusée et
  rien n'est envoyé.
- Un compte Metabase qui porterait l'e-mail du compte de service ne reçoit aucun document.
- Utilisateur dont le compte Metabase est créé après son document : base visible 6 s plus tard.
- Pannes : Grist arrêté, base de Grist arrêtée, Metabase arrêté. À chaque fois le passage échoue sans rien
  modifier dans Metabase, et le service reprend seul (12 s, 18 s, 45 s après le retour).
- Changement de la clé du compte de service : l'ancienne clé est refusée (401), le service s'arrête de modifier ;
  relancé avec la nouvelle clé, il la réécrit dans les 19 bases et les lectures reprennent aussitôt.
- Compte de service retiré de l'équipe par erreur : le passage échoue, aucune base n'est supprimée ; tout
  reprend quand il est remis.
- Suppression des bases inaccessibles à l'échéance (`ORPHAN_DELETE_AFTER_DAYS=0`) : 6 bases et leurs groupes
  supprimés, rien d'autre touché. Deux exemplaires du service tournaient en même temps pendant cet essai.
- Base ajoutée à la main par un administrateur : les groupes créés par le service n'y ont aucun droit.

**Charge** (`tests/load_test.py`) :

| Mesure | Résultat |
|---|---|
| 100 documents créés en 66 s par un utilisateur | Tous publiés et interrogeables 180 s après la première création, 0 erreur |
| Durée d'un passage sans changement, 119 puis 164 bases | 2 à 3 s |
| Graphe de permissions Metabase à 122 groupes | 0,6 Mo, lu en 0,4 s |
| 100 puis 45 documents supprimés d'un coup | Tous les accès retirés au passage suivant (45 groupes vidés en 4 s) |
| Mémoire du service | 27 Mo |
| Mémoire de Grist quand Metabase relit 119 bases en 28 s, **compte de service non propriétaire** | **De 0,7 à 4,2 Go**, retour à la normale en 20 s : pour un non-propriétaire, Grist ouvre chaque document téléchargé |

Ce dernier point a conduit à répartir les relectures quotidiennes sur 24 heures, à plafonner les créations par
passage, puis à rendre le compte de service propriétaire de l'espace d'équipe, ce qui supprime ces ouvertures
(mesures ci-dessous). Trois défauts sont aussi sortis de ces essais et ont été corrigés : un passage pouvait créer
67 bases d'affilée et durer 92 s ; 94 relectures échouaient en rafale quand des documents étaient supprimés pendant
un passage ; vider 100 groupes prenait 60 s (un appel par membre).

**Ce que le connecteur coûte à Grist** (compte de service propriétaire ; Grist seul sur le banc, 310 Mo au repos) :

| Appel fait à Grist | Petit document (0,3 Mo) | Gros document (300 000 lignes × 10 colonnes, 99 Mo sur disque) |
|---|---|---|
| Date de dernière modification (au plus toutes les 30 s par document interrogé) | 0 Mo, moins de 0,4 s | 0 Mo, 24 ms |
| Téléchargement par Metabase (après une modification) | +2 Mo, 0,6 s | +15 Mo, 1,6 s pour 28 Mo transférés |
| Copie sans lignes lue par le service (libellés, formats) | non mesuré | +8 Mo, 0,7 s pour 180 ko |
| *Pour comparaison : le même document ouvert dans Grist par un utilisateur* | *+52 Mo* | *+400 Mo, gardés 2 à 3 min après la dernière action* |

- Aucun de ces appels ne fait ouvrir le document par Grist : pas de moteur de formules lancé, rien dans son journal.
  Vérifié en redémarrant le service, qui a fait relire 22 documents en 80 s : aucune ouverture, mémoire stable.
- Cela tient au rôle du compte de service. Le même téléchargement fait avec la clé d'un simple éditeur fait ouvrir
  le document (vérifié) : ne rétrogradez pas le compte de service.
- Les 267 colonnes des 22 documents du banc ont été lues des deux façons (copie sans lignes, API de Grist) :
  0 différence. Si Grist ne fournit pas cette copie, le service revient à l'API, qui ouvre le document.
- Ce qui reste à la charge de Grist est du disque et du processeur, pas de la mémoire : à chaque téléchargement il
  copie le fichier du document sur son disque avant de l'envoyer.
- SQL natif (administrateur) sur une base publiée : `ATTACH`, extensions et écritures refusés.
- Service lancé avec un UID arbitraire, système de fichiers en lecture seule, sans capacités : passage correct.
- `scripts/smoke_test.py` sur la pile complète : 9 vérifications sur 9.
- `tests/import_test.py` : un document avec tous les types de colonnes et les cas pénibles (référence vide, date
  vide, erreur de formule, texte dans une colonne numérique, table de synthèse, pièce jointe) ; 29 vérifications
  sur 29 : tables, types, clés étrangères, libellés, formats, valeurs, filtres, regroupements, jointures.
- Dans l'interface de Metabase, avec un compte propriétaire : les références s'affichent par nom, et l'étape
  *Joindre des données* pré-remplit la condition dans les deux sens.
- Mode « règles Grist » avec la clé d'un éditeur bridé : la table et la colonne cachées sont absentes, la référence
  vers la table cachée reste un simple nombre, le reste est identique.

### Essai sur un cluster avec annuaire LDAP

Le banc de [tests/cluster](tests/cluster/README.md) est un Kubernetes à un nœud (k3s) avec un annuaire OpenLDAP.
Grist s'y connecte par OpenID Connect (Dex, branché sur l'annuaire), Metabase par sa connexion LDAP.
`openshift/metabase-grist.yaml` y est appliqué tel quel, sauf la `Route` (remplacée par un `Ingress`) et le nom de
l'image du service. **Ce n'est pas un OpenShift** : ni SCC, ni `Route`, ni construction d'image dans le cluster ;
l'image UBI du service n'a pas été construite.

| Vérification | Résultat |
|---|---|
| Pods sous la politique `restricted` et un UID arbitraire (1000680000), comme la SCC `restricted-v2` | Metabase, le service et Grist démarrent ; l'initContainer installe le pilote |
| Sans UID imposé (Kubernetes nu) | Le pod Metabase est refusé (`runAsNonRoot` et image qui démarre en root). Sur OpenShift, la SCC attribue l'UID |
| `NetworkPolicy` du manifeste | Metabase → Grist et sa propre base : ouvert. Metabase → base de Grist : bloqué. Service → base de Metabase : bloqué. Grist → Metabase : bloqué. Autre espace de noms → tout : bloqué |
| Comptes de l'annuaire | Même identifiant dans Grist et Metabase ; le compte Metabase est créé à la première connexion et reçoit ses bases au passage suivant |
| `tests/import_test.py` avec un utilisateur de l'annuaire | 29 sur 29 |
| `tests/invariants.py` | 3 utilisateurs × 5 documents : cohérent |

### Essai sur OpenShift (MicroShift)

`tests/cluster/up-microshift.sh` monte le même banc sur MicroShift 4.19 (OKD, Kubernetes 1.32, CRI-O), un nœud
dans un conteneur. C'est le code d'OpenShift pour ce qui compte ici : les SCC, le routeur et les `Route`.
`openshift/metabase-grist.yaml` y est appliqué tel quel, `Route` comprise ; seul le nom de l'image du service change.

| Vérification | Résultat |
|---|---|
| SCC | Tous les pods de l'espace de noms sont admis sous `restricted-v2`, avec l'UID que le cluster attribue (1000170000 ici). Aucun UID fixé à la main, aucune SCC ajoutée |
| Pilote | L'initContainer le copie, Metabase le charge ; le service tourne avec un système de fichiers en lecture seule |
| `Route` du manifeste | Admise par le routeur ; HTTP redirigé vers HTTPS ; connexion d'un compte de l'annuaire par HTTPS, cookies `Secure` |
| Mise en place (`bootstrap.py`) | Compte de service connecté par l'annuaire, rôle PostgreSQL, connexion LDAP de Metabase, Secret : sans retouche |
| `tests/import_test.py` avec un utilisateur de l'annuaire | 29 sur 29 |
| `tests/invariants.py` | 3 utilisateurs × 7 documents : cohérent |
| `tests/owners_test.py` | 0 écart avec la réponse de Grist |
| Délais | Modification dans Grist visible dans Metabase en 38 à 53 s ; nouveau propriétaire servi en 9 s ; propriétaire retiré en 62 s |
| `tests/load_test.py 30` | 30 documents publiés en 145 s ; un passage toutes les 64 s avec 37 bases |
| Navigateur | Un compte de l'annuaire se connecte à Metabase et ne voit que sa base |
| Grist en stockage objet (serveur S3 simulé) | `import_test.py` passe ; un document absent du disque de Grist est repris du bucket au téléchargement, Metabase affiche le bon contenu |

Ce que ce banc ne montre pas :

- **Les `NetworkPolicy`** : cette construction de MicroShift utilise le réseau kindnet, qui les accepte sans les
  appliquer (tout est resté joignable). Elles n'ont été vérifiées que sur k3s. Sur la cible, OVN-Kubernetes les
  applique : rejouez-y les sondes du tableau précédent.
- Le registre interne et la construction de l'image du service (`oc new-build`, image Red Hat) : MicroShift n'en
  a pas, l'image vient du poste. Les autres images étaient préchargées : leur téléchargement par le cluster n'est
  pas essayé.
- Plusieurs nœuds, la classe de stockage du cluster, un vrai S3, l'annuaire et le SSO de l'entreprise.
| Délais mesurés | Nouveau document utilisable dans Metabase : 44 et 56 s. Valeur modifiée : 28 à 51 s. Nouvelle colonne : 90 s |
| Premier passage du service après son démarrage | Refusé au réseau une fois (règles pas encore appliquées au nouveau pod), réussi au passage suivant |

Trois agents Haiku ont ensuite joué des utilisateurs ordinaires, uniquement par le navigateur
(`tests/cluster/ui.js`, 70 à 90 gestes chacun) : une chargée d'études sur « Suivi des ventes » (400 commandes), un
responsable formation sur « Plan de formation 2026 », une nouvelle arrivée sans document.

| Ce qu'ils ont réussi sans aide | |
|---|---|
| Connexion aux deux outils avec l'identifiant de l'annuaire | Au premier essai, les trois |
| Retrouver son document dans Metabase | Oui, par *Données → Bases de données* |
| Colonnes lisibles, client et produit affichés par leur nom | Oui |
| Commandes par statut, montant par mois, par segment de client, par produit | Oui, totaux cohérents entre eux (6 781 500) |
| Coût des formations réalisées par service de l'agent (colonne d'une table liée) | Oui : chercher « Service » propose *Agent → Service* |
| Un document créé à la main dans Grist, puis un graphique dans Metabase | Oui : base présente à sa première vérification (environ 3 min après), types reconnus, total juste |
| Le document d'une collègue | Invisible, y compris par la recherche |

| Ce qui les a gênés | Origine | Suite donnée |
|---|---|---|
| Rien dans Metabase n'explique où sont les documents Grist ni pourquoi celui d'une collègue, qu'on ouvre pourtant dans Grist, n'y est pas | Règle de publication (propriétaires seulement) | Description sur chaque base ; message type à diffuser (§5) |
| « Home / Suivi des ventes » : on ne sait pas ce qu'est « Home », ni que c'est Grist | Nom du dossier Grist | `DATABASE_NAME` |
| Dates « décembre 15, 2025 », heures en AM/PM | Réglage Metabase | Format français (§5), appliqué par les scripts d'installation |
| Une modification n'apparaissait qu'après 5 min au pire (mesuré ensuite : 281 s) | Copie relue toutes les 5 min | Détection de changement : 28 à 51 s |
| Seule la collection personnelle est proposée pour enregistrer | `SHARED_COLLECTIONS=closed` | Choix à faire (§8, point 1) |
| Regrouper par une colonne d'une table liée : il faut la chercher par son nom ; un regroupement mal choisi se retire difficilement ; une note de 1 à 5 est découpée en classes ; le sélecteur de dates n'a pas accepté une date de fin tapée au clavier | Éditeur de Metabase | Aucune : cela relève de la formation des utilisateurs |
| Grist en anglais, page de connexion Dex en anglais | Banc d'essai | Aucune |

Deux étapes n'ont pas été terminées par les agents et ont été refaites à la main : l'étape *Joindre des données*
(condition pré-remplie, vue dans le navigateur) et l'ajout d'une colonne (visible en 90 s). Un agent a affirmé que
le montant calculé ne suivait pas la quantité modifiée : c'est faux, Grist et Metabase affichaient la même valeur.

## 7. Sécurité

Voir **[SECURITE.md](SECURITE.md)** : ce que le service lit dans la base PostgreSQL de Grist et avec quel rôle,
pourquoi Metabase lui-même ne doit jamais y accéder, le compte de service, le comportement face aux règles d'accès
fines, les secrets, les NetworkPolicy et les pièges des droits Metabase.

## 8. Limites connues et avis

**État : le montage tient sur le banc d'essai et sur un OpenShift à un nœud (MicroShift) ; il n'a pas tourné
sur le cluster cible.**

Ce qu'il faut savoir avant de décider :

1. **Les collections partagées de Metabase sont fermées à « Tous les utilisateurs ».** C'est le prix de la
   garantie « seuls les propriétaires lisent ». Chacun enregistre ses questions dans sa collection personnelle ;
   un administrateur peut ouvrir une collection à un groupe précis. **Sur un Metabase déjà utilisé, le contenu de
   « Nos analyses » devient invisible aux non-administrateurs dès le premier passage.** `SHARED_COLLECTIONS=untouched`
   désactive cette fermeture, et rouvre le risque.
2. **Délai de retrait = intervalle entre deux passages** (60 s par défaut), plus la durée de vie de la copie pour
   un document dont le compte de service perd l'accès. **Si le service est arrêté ou en échec, les droits Metabase
   restent figés** : aucun n'est ajouté, mais aucun n'est retiré non plus. Surveillez `/healthz` (la sonde du
   manifeste redémarre le pod) et alertez sur un échec qui dure.
3. **Le compte de service est propriétaire de l'équipe Grist** : sa clé permet de modifier et de supprimer tous
   les documents de l'équipe. Elle est enregistrée (chiffrée) dans chaque base Metabase. Réglez
   `MB_GRIST_ALLOWED_URLS` sur Metabase, sinon un administrateur Metabase peut se la faire envoyer ; protégez le
   Secret et faites tourner la clé comme un mot de passe d'administration.
4. **Les administrateurs Metabase voient toutes les bases.** Les propriétaires de l'équipe Grist aussi (ils sont
   propriétaires par héritage) ; `OWNERS=direct` les exclut.
5. **Un propriétaire peut toujours rediffuser ses données** (export, question placée dans une collection qu'un
   administrateur a ouverte). Comme dans Grist.
6. **Documents avec règles d'accès** : publiés en entier à leurs propriétaires. Les règles ne sont pas
   reproduites dans Metabase : un lecteur ou un éditeur bridé par des règles n'a rien dans Metabase.
7. **Documents privés** (héritage de l'équipe coupé) : non publiés, même un propriétaire de l'équipe ne les voit
   pas.
8. **Une base Metabase par document.** Pas de jointure entre documents dans l'éditeur graphique.
9. **Ce qui ne passe pas dans Metabase** : les pièces jointes (elles n'apparaissent pas ; tant qu'un document les
   garde en stockage interne, leurs fichiers voyagent avec lui à chaque téléchargement, ce qui coûte du réseau et
   du disque : passez-les en stockage externe, §5) ; les tables de synthèse (à refaire avec *Résumer*) ;
   les listes (`ChoiceList`, `RefList`) arrivent en texte « a, b », filtrables par « contient » mais pas une valeur
   par ligne ; les noms de tables sont les identifiants Grist ; une formule sans type qui renvoie une date arrive
   en texte : donnez-lui le type Date dans Grist. Après un changement de version du pilote, lancez *Synchroniser
   le schéma* sur les bases existantes (sinon Metabase le fait dans les 24 h).
10. **Le service dépend du schéma interne de Grist** (cinq tables de droits) et le pilote de l'API interne des
   pilotes Metabase. Épinglez les deux versions ; rejouez `tests/owners_test.py` et `scripts/smoke_test.py` avant
   chaque montée de version. D'après le
   [journal des changements](https://github.com/metabase/metabase/blob/master/docs/developers-guide/driver-changelog.md),
   une seule version de Metabase entre 0.50 et 0.65 a cassé une fonction de ce type.
11. **Copie complète à chaque actualisation.** Un document de 50 400 lignes pèse 3,4 Mo et se télécharge en 0,2 s.
    Au-delà de quelques centaines de Mo, préférez une réplication vers PostgreSQL.
12. **La clé du compte de service circule en HTTP entre les pods.** Passez par la route HTTPS de Grist
    (`GRIST_URL_FOR_METABASE`) ou un service mesh si la politique de l'entreprise l'exige.
13. **Côté Grist sur OpenShift, indépendamment du connecteur** : sous UID aléatoire, Grist exécute les formules
    sans sandbox. À traiter avec l'équipe plateforme.

**Échelle.** Testé jusqu'à 164 documents publiés. Au-delà de quelques centaines, le point à mesurer avant de
généraliser est le graphe de permissions de Metabase, qui grandit comme le carré du nombre de documents. La mémoire
de Grist ne dépend pas du connecteur tant que le compte de service est propriétaire (§6, « Ce que le connecteur
coûte à Grist ») ; elle suit, comme avant, les documents que les utilisateurs ouvrent dans Grist.

**Non testé :**

- le cluster cible : les manifestes ont tourné sur MicroShift (§6), pas sur un OpenShift à plusieurs nœuds ;
- les `NetworkPolicy` sous OVN-Kubernetes (vérifiées sur k3s seulement) ;
- la construction de l'image du service sur l'image de base Red Hat (testée sur l'image Python officielle) ;
- le LDAP : le service suppose que l'e-mail est le même dans Grist et Metabase, et que la synchronisation des
  groupes LDAP de Metabase ne touche pas aux groupes qu'il crée ;
- un vrai stockage S3 pour Grist (essayé sur un serveur S3 simulé), plusieurs réplicas Metabase, des documents
  de plusieurs centaines de Mo.

Le mode « règles Grist » du pilote (une base montrant seulement ce qu'un compte voit) existe toujours pour une base
ajoutée à la main par un administrateur ; il charge chaque table en mémoire et convient aux documents moyens.

Côté interface, rien n'est ajouté à Metabase : les documents apparaissent dans *Bases de données*, sous le nom
« Dossier / Document ».
