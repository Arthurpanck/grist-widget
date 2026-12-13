#!/bin/sh
# OpenShift bench: MicroShift (OKD 4.19) in a container, with the same directory, Grist and databases as the k3s
# bench (up.sh), and the integration installed from openshift/metabase-grist.yaml, Route included.
#
#   tests/cluster/up-microshift.sh          then:  . tests/cluster/env-microshift.sh && python3 tests/cluster/bootstrap.py
#   tests/cluster/up-microshift.sh down     removes the cluster
#
# What it has that the k3s bench has not: the SecurityContextConstraints (pods run under "restricted-v2" with the
# UID that OpenShift picks for the namespace), the OpenShift router and Route objects, CRI-O.
# What it still has not: the internal registry and image builds (the sync image is loaded from the local Docker),
# several nodes, OVN-Kubernetes (this build uses kindnet), a storage class (three hostPath volumes are declared).
#
# Needs Docker, the driver jar (driver/build.sh), the image grist-metabase-sync:dev (docker build -t ... sync) and
# "172.31.0.10 grist.lab.test metabase.lab.test dex.lab.test" in /etc/hosts.
# IMAGE_MIRROR as in up.sh. USHIFT_SANDBOX=1 is for nested sandboxes without CAP_SYS_RESOURCE (see below).
set -e
cd "$(dirname "$0")/../.."
MIRROR="${IMAGE_MIRROR:-}"
USHIFT=quay.io/minc-org/minc:4.19.0-okd-scos.17-amd64
NODE_IP=172.31.0.10
OC="docker exec -i microshift oc --kubeconfig /var/lib/microshift/resources/kubeadmin/kubeconfig"

if [ "$1" = down ]; then
  docker rm -f microshift >/dev/null 2>&1 || true
  docker volume rm microshift-images >/dev/null 2>&1 || true
  docker network rm ushiftnet >/dev/null 2>&1 || true
  exit 0
fi

SANDBOX_MOUNTS=""
if [ -n "$USHIFT_SANDBOX" ]; then
  # Only where the host withholds CAP_SYS_RESOURCE (nested sandboxes): a container may then neither lower its
  # oom_score_adj nor receive that capability, and every pod fails to start. This wrapper removes both requests
  # from what CRI-O hands to crun. Not for a real cluster.
  conf="$(mktemp -d)"
  cat > "$conf/crun-sandbox" <<'EOF'
#!/bin/sh
bundle=""
prev=""
for arg in "$@"; do
  if [ "$prev" = "--bundle" ] || [ "$prev" = "-b" ]; then bundle="$arg"; break; fi
  prev="$arg"
done
if [ -n "$bundle" ] && [ -f "$bundle/config.json" ]; then
  jq 'if .process then .process |= del(.oomScoreAdj) else . end
      | if .process.capabilities then
          .process.capabilities |= with_entries(.value |= map(select(. != "CAP_SYS_RESOURCE")))
        else . end' "$bundle/config.json" > "$bundle/config.json.tmp" && mv "$bundle/config.json.tmp" "$bundle/config.json"
fi
exec /usr/bin/crun "$@"
EOF
  chmod 755 "$conf/crun-sandbox"
  cat > "$conf/20-sandbox.conf" <<'EOF'
[crio.runtime]
cgroup_manager = "cgroupfs"
conmon_cgroup = "pod"
default_runtime = "crun-sandbox"
default_sysctls = []

[crio.runtime.runtimes.crun-sandbox]
runtime_path = "/usr/local/bin/crun-sandbox"
runtime_type = "oci"
EOF
  printf 'kubelet:\n  featureGates:\n    KubeletInUserNamespace: true\n' > "$conf/20-sandbox.yaml"
  SANDBOX_MOUNTS="-v /dev/null:/dev/kmsg -v $conf/crun-sandbox:/usr/local/bin/crun-sandbox:ro
    -v $conf/20-sandbox.conf:/etc/crio/crio.conf.d/20-sandbox.conf:ro
    -v $conf/20-sandbox.yaml:/etc/microshift/config.d/20-sandbox.yaml:ro"
fi

docker image inspect "$USHIFT" >/dev/null 2>&1 || docker pull -q "$USHIFT" >/dev/null
docker network inspect ushiftnet >/dev/null 2>&1 || docker network create --subnet 172.31.0.0/24 ushiftnet >/dev/null
# shellcheck disable=SC2086
docker inspect microshift >/dev/null 2>&1 || docker run -d --name microshift --privileged --network ushiftnet --ip "$NODE_IP" --hostname 127.0.0.1.nip.io \
  -p 127.0.0.1:6443:6443 -v microshift-images:/host-container $SANDBOX_MOUNTS "$USHIFT" >/dev/null

until $OC get nodes 2>/dev/null | grep -q " Ready"; do sleep 3; done
until $OC -n openshift-ingress rollout status deploy/router-default --timeout=10s >/dev/null 2>&1; do sleep 3; done

load() {  # load <image name in the cluster> [<local image to use for it>]
  src="${2:-$MIRROR$1}"
  if docker exec microshift podman image exists "$1" 2>/dev/null; then return; fi
  docker image inspect "$src" >/dev/null 2>&1 || docker pull -q "$src" >/dev/null
  [ "$src" = "$1" ] || docker tag "$src" "$1"
  docker save "$1" | docker exec -i microshift podman load -q >/dev/null
  echo "image loaded: $1"
}
for image in postgres:16-alpine osixia/openldap:1.5.0 dexidp/dex:v2.41.1 gristlabs/grist:latest \
             metabase/metabase:v0.65.7.3; do
  load "$image"
done
load grist-metabase-sync:dev grist-metabase-sync:dev

# No storage class in this build: three volumes on the node's disk for the three claims of grist.yaml.
docker exec microshift sh -c 'mkdir -p /var/lib/lab-pv/1 /var/lib/lab-pv/2 /var/lib/lab-pv/3 && chmod 777 /var/lib/lab-pv/*'
for n in 1 2 3; do
  printf 'apiVersion: v1\nkind: PersistentVolume\nmetadata: {name: lab-pv-%s}\nspec:\n  capacity: {storage: 5Gi}\n  accessModes: [ReadWriteOnce]\n  persistentVolumeReclaimPolicy: Delete\n  hostPath: {path: /var/lib/lab-pv/%s}\n' "$n" "$n"
  echo ---
done | $OC apply -f - >/dev/null

# The bench manifests, the OpenShift way: no UID chosen by hand (the SCC assigns the namespace's), Routes instead
# of Ingresses. The directory and Dex are test fixtures that run as root: they get "anyuid", nothing else does.
$OC get namespace annuaire >/dev/null 2>&1 || $OC create namespace annuaire >/dev/null
$OC adm policy add-scc-to-user anyuid -z default -n annuaire >/dev/null
python3 - <<PY | $OC apply -f - >/dev/null
import re
out = []
for path in ("tests/cluster/annuaire.yaml", "tests/cluster/grist.yaml"):
    for doc in open(path).read().split("\n---\n"):
        doc = re.sub(r"runAsUser: \d+, runAsGroup: \d+, fsGroup: \d+, ", "", doc).replace("172.30.0.10", "$NODE_IP")
        ingress = re.search(r"^kind: Ingress\nmetadata: \{name: (\S+), namespace: (\S+)\}", doc, re.M)
        if ingress:
            name, namespace = ingress.groups()
            host = re.search(r"host: (\S+)", doc).group(1)
            port = re.search(r"number: (\d+)", doc).group(1)
            doc = (f"apiVersion: route.openshift.io/v1\nkind: Route\nmetadata: {{name: {name}-lab, namespace: {namespace}}}\n"
                   f"spec:\n  host: {host}\n  to: {{kind: Service, name: {name}}}\n  port: {{targetPort: {port}}}\n")
        out.append(doc)
print("\n---\n".join(out))
PY
$OC -n annuaire rollout status deploy/openldap --timeout=180s >/dev/null
tries=0
until out=$($OC -n annuaire exec -i deploy/openldap -- ldapadd -c -x -H ldap://localhost \
              -D cn=admin,dc=entreprise,dc=test -w annuaire-admin < tests/cluster/annuaire.ldif 2>&1) \
      || { echo "$out" | grep -q "Already exists" && ! echo "$out" | grep -q "contact LDAP"; }; do
  tries=$((tries + 1))
  [ "$tries" -lt 60 ] || { echo "$out"; exit 1; }
  sleep 2
done

# The integration, as the manifest's header says: driver ConfigMap, Secret, then the manifest itself, Route
# included. One difference: the sync image comes from the node instead of the internal registry.
docker cp plugins/grist.metabase-driver.jar microshift:/tmp/grist.metabase-driver.jar
$OC -n donnees create configmap metabase-grist-driver --from-file=/tmp/grist.metabase-driver.jar \
  --dry-run=client -o yaml | $OC -n donnees apply -f - >/dev/null
$OC -n donnees get secret metabase-grist >/dev/null 2>&1 || $OC -n donnees create secret generic metabase-grist \
  --from-literal=mb-db-pass=metabase-db-pass \
  --from-literal=mb-encryption-secret-key="$(openssl rand -base64 32)" >/dev/null
sed "s#image-registry.openshift-image-registry.svc:5000/CHANGE-ME-NAMESPACE/grist-metabase-sync:latest#docker.io/library/grist-metabase-sync:dev#" \
  openshift/metabase-grist.yaml | $OC -n donnees apply -f - >/dev/null
$OC -n donnees rollout status deploy/grist --timeout=300s >/dev/null
$OC -n donnees rollout status deploy/metabase --timeout=600s >/dev/null
echo "cluster ready: http://grist.lab.test  http://metabase.lab.test"
echo "next: . tests/cluster/env-microshift.sh && python3 tests/cluster/bootstrap.py"
