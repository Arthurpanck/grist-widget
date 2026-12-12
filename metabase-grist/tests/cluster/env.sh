# source tests/cluster/env.sh : point tests/lab.py and the tests at the Kubernetes bench
export LAB_LOGIN=ldap
export GRIST_URL=http://grist.lab.test
export METABASE_URL=http://metabase.lab.test
export METABASE_ADMIN_PASSWORD='Metabase-Lab-2026!'
# written by bootstrap.py: the Metabase API key the tests use as administrator
if [ -f "$(dirname "${BASH_SOURCE[0]:-$0}")/.secrets" ]; then . "$(dirname "${BASH_SOURCE[0]:-$0}")/.secrets"; fi
