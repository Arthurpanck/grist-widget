-- Read-only PostgreSQL role for grist-metabase-sync, on Grist's home database.
--
-- It can read who belongs to which group and which group owns which document, and nothing else: no document
-- names, no API keys (users.api_key), no sessions. Document contents are not in this database at all.
--
--   psql -U <grist db owner> -d grist -v role_password="'...'" -f grist-db-role.sql
--
-- Safe to run again (after a Grist upgrade, or to change the password).

DO $$ BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'grist_metabase_ro') THEN
    CREATE ROLE grist_metabase_ro LOGIN;
  END IF;
END $$;

ALTER ROLE grist_metabase_ro WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD :role_password;
ALTER ROLE grist_metabase_ro SET default_transaction_read_only = on;

REVOKE ALL ON ALL TABLES IN SCHEMA public FROM grist_metabase_ro;

GRANT SELECT (doc_id, group_id)      ON acl_rules    TO grist_metabase_ro;
GRANT SELECT (id, name)              ON groups       TO grist_metabase_ro;
GRANT SELECT (group_id, subgroup_id) ON group_groups TO grist_metabase_ro;
GRANT SELECT (group_id, user_id)     ON group_users  TO grist_metabase_ro;
GRANT SELECT (user_id, email)        ON logins       TO grist_metabase_ro;
-- sizes of each document (rows, data, attached files) and whether it has access rules; no name, no content
GRANT SELECT (id, usage)             ON docs         TO grist_metabase_ro;
