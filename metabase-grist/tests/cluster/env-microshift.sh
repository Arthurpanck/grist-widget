# source tests/cluster/env-microshift.sh : point tests/lab.py and the tests at the MicroShift bench
. "$(dirname "${BASH_SOURCE[0]:-$0}")/env.sh"
LAB_OC="docker exec -i microshift oc --kubeconfig /var/lib/microshift/resources/kubeadmin/kubeconfig"
export LAB_KUBECTL="$LAB_OC -n donnees"
export LAB_LDAPADD="$LAB_OC -n annuaire exec -i deploy/openldap -- ldapadd -x -H ldap://localhost -D cn=admin,dc=entreprise,dc=test -w annuaire-admin"
