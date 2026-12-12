#!/bin/sh
# Kubernetes bench: a one-node cluster (k3s in a container) with what the target has (a directory, Grist with
# OpenID Connect logins, PostgreSQL) and the integration installed from openshift/metabase-grist.yaml.
#
#   tests/cluster/up.sh            then:  . tests/cluster/env.sh && python3 tests/cluster/bootstrap.py
#   tests/cluster/up.sh down       removes the cluster
#
# K3S_NO_OOM_SCORE_ADJ=1 is for nested sandboxes only (see below); SYNC_IMAGE_PREBUILT=1 reuses an existing
# grist-metabase-sync:dev image instead of building it.
# Needs Docker, the driver jar (driver/build.sh) and "172.30.0.10 grist.lab.test metabase.lab.test dex.lab.test"
# in /etc/hosts. Images come from Docker Hub, or from IMAGE_MIRROR (for example IMAGE_MIRROR=mirror.gcr.io/).
# The node gets its images from the local Docker, so the cluster itself needs no registry access.
set -e
cd "$(dirname "$0")/../.."
MIRROR="${IMAGE_MIRROR:-}"
K3S=rancher/k3s:v1.31.5-k3s1
K="docker exec -i k3s kubectl"

if [ "$1" = down ]; then
  docker rm -f k3s >/dev/null 2>&1 || true
  docker volume rm k3s-data >/dev/null 2>&1 || true
  docker network rm k3snet >/dev/null 2>&1 || true
  exit 0
fi

load() {  # load <image name in the cluster> [<local image to use for it>]
  src="${2:-$MIRROR$1}"
  docker image inspect "$src" >/dev/null 2>&1 || docker pull -q "$src" >/dev/null
  [ "$src" = "$1" ] || docker tag "$src" "$1"
  docker save "$1" | docker exec -i k3s ctr -n k8s.io images import --platform linux/amd64 - >/dev/null
  echo "image loaded: $1"
}

docker image inspect "$MIRROR$K3S" >/dev/null 2>&1 || docker pull -q "$MIRROR$K3S" >/dev/null
docker network inspect k3snet >/dev/null 2>&1 || docker network create --subnet 172.30.0.0/24 k3snet >/dev/null
docker run -d --name k3s --privileged --network k3snet --ip 172.30.0.10 --hostname k3s \
  --tmpfs /run --tmpfs /var/run -v k3s-data:/var/lib/rancher/k3s "$MIRROR$K3S" server --disable=metrics-server >/dev/null

until docker exec k3s ctr version >/dev/null 2>&1; do sleep 1; done

if [ -n "$K3S_NO_OOM_SCORE_ADJ" ]; then
  # Only where the host forbids lowering oom_score_adj (nested sandboxes): pods then fail with "can't get final
  # child's PID from pipe". Kubernetes asks for it on every pod; this drops the request. Not for a real cluster.
  docker exec k3s sh -c 'mv /bin/runc /bin/runc.real && printf "#!/bin/sh\nfor a in \"\$@\"; do case \"\$prev\" in --bundle) sed -i -E \"s/\\\\\"oomScoreAdj\\\\\":-[0-9]+/\\\\\"oomScoreAdj\\\\\":0/\" \"\$a/config.json\";; esac; prev=\"\$a\"; done\nexec /bin/runc.real \"\$@\"\n" > /bin/runc && chmod +x /bin/runc'
fi

for image in rancher/mirrored-pause:3.6 rancher/mirrored-coredns-coredns:1.12.0 rancher/local-path-provisioner:v0.0.30 \
             rancher/mirrored-library-busybox:1.36.1 rancher/klipper-helm:v0.9.3-build20241008 \
             rancher/klipper-lb:v0.4.9 rancher/mirrored-library-traefik:2.11.18 \
             postgres:16-alpine osixia/openldap:1.5.0 dexidp/dex:v2.41.1 gristlabs/grist:latest; do
  load "$image"
done
load metabase/metabase:v0.65.7.3
[ -n "$SYNC_IMAGE_PREBUILT" ] || docker build -q -t grist-metabase-sync:dev sync >/dev/null
load grist-metabase-sync:dev grist-metabase-sync:dev

until $K get nodes 2>/dev/null | grep -q " Ready"; do sleep 2; done
# the ingress controller's namespace plays the OpenShift router's (see the NetworkPolicies of the manifest)
$K label ns kube-system network.openshift.io/policy-group=ingress --overwrite >/dev/null
$K apply -f - < tests/cluster/annuaire.yaml >/dev/null
$K apply -f - < tests/cluster/grist.yaml >/dev/null
$K -n annuaire rollout status deploy/openldap --timeout=180s >/dev/null
# the directory restarts once while it initialises: try until every entry is in
tries=0
until out=$($K -n annuaire exec -i deploy/openldap -- ldapadd -c -x -H ldap://localhost \
              -D cn=admin,dc=entreprise,dc=test -w annuaire-admin < tests/cluster/annuaire.ldif 2>&1) \
      || { echo "$out" | grep -q "Already exists" && ! echo "$out" | grep -q "contact LDAP"; }; do
  tries=$((tries + 1))
  [ "$tries" -lt 60 ] || { echo "$out"; exit 1; }
  sleep 2
done

# The integration, as on OpenShift: driver ConfigMap, Secret, then the manifest. Two differences: the Route is
# replaced by an Ingress, and the UID that OpenShift assigns to the namespace is set by hand.
docker cp plugins/grist.metabase-driver.jar k3s:/tmp/grist.metabase-driver.jar
$K -n donnees create configmap metabase-grist-driver --from-file=/tmp/grist.metabase-driver.jar >/dev/null
$K -n donnees create secret generic metabase-grist --from-literal=mb-db-pass=metabase-db-pass \
  --from-literal=mb-encryption-secret-key="$(openssl rand -base64 32)" >/dev/null
python3 - <<'PY' | $K -n donnees apply -f - >/dev/null
import re
docs = open("openshift/metabase-grist.yaml").read().split("\n---\n")
docs = [d for d in docs if not re.search(r"^kind: Route$", d, re.M)]
print("\n---\n".join(docs).replace(
    "image-registry.openshift-image-registry.svc:5000/CHANGE-ME-NAMESPACE/grist-metabase-sync:latest",
    "grist-metabase-sync:dev"))
PY
for deployment in metabase grist-metabase-sync; do
  $K -n donnees patch deployment "$deployment" --type merge -p \
    '{"spec":{"template":{"spec":{"securityContext":{"runAsUser":1000680000,"runAsGroup":0,"fsGroup":1000680000}}}}}' >/dev/null
done
$K -n donnees rollout status deploy/grist --timeout=300s >/dev/null
$K -n donnees rollout status deploy/metabase --timeout=600s >/dev/null
echo "cluster ready: http://grist.lab.test  http://metabase.lab.test"
echo "next: . tests/cluster/env.sh && python3 tests/cluster/bootstrap.py"
