# Banc d'essai Kubernetes + LDAP

Un cluster à un nœud (k3s dans un conteneur) qui reproduit ce que la cible a de particulier :

| Sur la cible | Sur ce banc |
|---|---|
| OpenShift, SCC `restricted-v2`, UID aléatoire par projet | Kubernetes (k3s), espace de noms en *Pod Security* `restricted`, UID 1000680000 imposé aux pods |
| Routeur OpenShift, objets `Route` | Traefik, objets `Ingress` ; son espace de noms porte l'étiquette du routeur OpenShift |
| `NetworkPolicy` | Les mêmes, appliquées par k3s |
| Annuaire LDAP de l'entreprise | OpenLDAP (`dc=entreprise,dc=test`) |
| Connexion à Grist par l'annuaire | OpenID Connect : Dex, branché sur l'annuaire (Grist n'a pas de connexion LDAP directe) |
| Connexion à Metabase par l'annuaire | Connexion LDAP de Metabase (édition libre) |
| Grist, sa base PostgreSQL, la base de Metabase | Déployés par `grist.yaml` |
| L'intégration | `openshift/metabase-grist.yaml` du dépôt, appliqué tel quel sauf la `Route` et le nom de l'image du service |

Ce n'est pas un OpenShift : ni SCC, ni `Route`, ni registre interne, ni construction d'image dans le cluster. Pour les SCC
et les `Route`, voir le banc MicroShift en fin de page.

## Monter le banc

```bash
./driver/build.sh
```

```bash
echo "172.30.0.10 grist.lab.test metabase.lab.test dex.lab.test" | sudo tee -a /etc/hosts
```

```bash
tests/cluster/up.sh
```

```bash
. tests/cluster/env.sh && python3 tests/cluster/bootstrap.py
```

Dans un bac à sable imbriqué où les pods échouent avec « can't get final child's PID from pipe » (l'hôte interdit
d'abaisser `oom_score_adj`), lancez `K3S_NO_OOM_SCORE_ADJ=1 tests/cluster/up.sh`.

`bootstrap.py` fait ce qu'un administrateur fait à la main sur la cible : première connexion du compte de service
`svc-metabase` à Grist, rôle Propriétaire de l'équipe, clé API ; rôle PostgreSQL en lecture seule ; premier
administrateur Metabase, connexion LDAP, clé API ; secret `metabase-grist` complété.

## S'en servir

Avec `. tests/cluster/env.sh`, les outils de `tests/` visent ce banc et les utilisateurs sont ceux de l'annuaire :

```bash
python3 tests/lab.py adduser camille.martin editors
```

```bash
python3 tests/cluster/seed_users.py
```

```bash
python3 tests/import_test.py --user camille.martin
```

```bash
python3 tests/invariants.py --wait 60
```

`adduser` crée la personne dans l'annuaire (mot de passe `Lab-<identifiant>-2026`), la connecte une première fois
à Grist (par Dex) et à Metabase (par LDAP), et lui donne un rôle dans l'équipe Grist.

`ui.js` pilote un vrai navigateur, un geste à la fois, pour essayer les deux interfaces comme une personne :

```bash
node tests/cluster/ui.js camille.martin start
```

```bash
node tests/cluster/ui.js camille.martin goto http://metabase.lab.test
```

```bash
node tests/cluster/ui.js camille.martin shot accueil
```

## Démonter

```bash
tests/cluster/up.sh down
```

## Le même banc sur OpenShift (MicroShift)

`up-microshift.sh` remplace k3s par MicroShift 4.19 (OKD) dans un conteneur : SCC, routeur OpenShift, `Route`,
CRI-O. Les pods tournent sous `restricted-v2` avec l'UID attribué par le cluster, et le manifeste du dépôt est
appliqué avec sa `Route`. Il faut l'image `grist-metabase-sync:dev` (`docker build -t grist-metabase-sync:dev sync`)
et, dans `/etc/hosts`, `172.31.0.10 grist.lab.test metabase.lab.test dex.lab.test`.

```bash
tests/cluster/up-microshift.sh
```

```bash
. tests/cluster/env-microshift.sh && python3 tests/cluster/bootstrap.py
```

Tout ce qui précède s'utilise ensuite de la même façon, après `. tests/cluster/env-microshift.sh`.

Ce banc n'applique pas les `NetworkPolicy` (réseau kindnet) et n'a ni registre interne, ni classe de stockage
(trois volumes sur le disque du nœud), ni plusieurs nœuds. La `Route` du manifeste répond sur
`metabase-donnees.apps.127.0.0.1.nip.io` (HTTPS, certificat du routeur) ; les outils de test passent par des
routes HTTP `*.lab.test` ajoutées pour eux. Dans un bac à sable imbriqué sans `CAP_SYS_RESOURCE`, où aucun pod ne
démarre, lancez `USHIFT_SANDBOX=1 tests/cluster/up-microshift.sh`.

```bash
tests/cluster/up-microshift.sh down
```
