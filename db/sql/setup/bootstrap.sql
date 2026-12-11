-- =====================================================================
-- Server bootstrap: the roles and the two databases that metadata.sql and hm_index.sql
-- assume exist. Run once per server, by an administrator, before either script:
--
--   psql -v ON_ERROR_STOP=1 -h HOST -U ADMIN -d postgres -f src/main/resources/db/bootstrap.sql
--
-- ADMIN is a superuser, or a role with CREATEROLE and CREATEDB (on Azure, a member of the
-- Entra administrators group). Needs psql (it uses \gexec) and PostgreSQL 16+.
-- Safe to re-run, from any database: it creates only what is missing and re-applies
-- attributes and grants. It never drops anything; bootstrap-clean.sql does.
--
-- After it, the schema scripts run as deploy_migrations, which every session in the two
-- databases turns into bdc_dp_owner (see the end of this file), so the objects they
-- create are owned by bdc_dp_owner:
--
--   psql -v ON_ERROR_STOP=1 -U deploy_migrations -d bdc_dp_metadata -f schema/db/metadata.sql
--   psql -v ON_ERROR_STOP=1 -U deploy_migrations -d bdc_dp_hm_index -f schema/db/hm_index.sql
--   (or both at once, as deploy_migrations: java -jar target/app.jar setup-db)
--
-- Login roles (deploy_migrations, middleware, clearinghouse, rebuild_job) are created
-- without passwords. On a plain PostgreSQL server, give the ones that will log in a
-- password afterwards, e.g. \password deploy_migrations. On Azure, create each login role
-- first as an Entra principal, connected to postgres:
--   SELECT * FROM pgaadauth_create_principal_with_oid('rebuild_job', '<object id>', 'service', false, false);
-- (for an app registration, the object ID of its service principal). This script then
-- leaves those roles in place and only sets their attributes, limits and grants.
-- api_search, api_counting and api_public don't log in: the middleware logs in as
-- middleware and switches to one of them with SET ROLE.
-- See schema/db/README.md, "Roles and Entra identities".
-- =====================================================================

\set ON_ERROR_STOP on

-- PostgreSQL 16 or later: the membership checks below use the SET and INHERIT options
-- that 16 introduced.
DO $$
BEGIN
  IF pg_catalog.current_setting('server_version_num')::int < 160000 THEN
    RAISE EXCEPTION 'PostgreSQL 16 or later is required; this server is %',
      pg_catalog.current_setting('server_version');
  END IF;
END
$$;

-- ---------------------------------------------------------------------
-- Roles. Role names are the same in every environment.
-- ---------------------------------------------------------------------
DO $$
DECLARE
  r record;
BEGIN
  FOR r IN SELECT * FROM (VALUES
      ('bdc_dp_owner',      false),  -- owns every object; no one logs in as it
      ('deploy_migrations', true),   -- CI/CD pipeline; acts as bdc_dp_owner
      ('rebuild_job',       true),   -- Databricks job
      ('middleware',        true),   -- the middleware; holds nothing itself, SET ROLEs to the api_* roles
      ('api_search',        false),  -- reached by middleware through SET ROLE
      ('api_counting',      false),
      ('api_public',        false),
      ('clearinghouse',     true)
    ) AS t(name, login)
  LOOP
    IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = r.name) THEN
      EXECUTE format('CREATE ROLE %I %s', r.name, CASE WHEN r.login THEN 'LOGIN' ELSE 'NOLOGIN' END);
      RAISE NOTICE 'created role %', r.name;
    END IF;
  END LOOP;
END
$$;

ALTER ROLE bdc_dp_owner NOLOGIN;

-- The api_* roles are reached only through middleware's SET ROLE. Servers bootstrapped
-- before that change created them LOGIN with their own connection limits; undo both.
ALTER ROLE api_search    NOLOGIN CONNECTION LIMIT -1;
ALTER ROLE api_counting  NOLOGIN CONNECTION LIMIT -1;
ALTER ROLE api_public    NOLOGIN CONNECTION LIMIT -1;

-- middleware holds no privileges of its own (NOINHERIT): each connection pool runs
-- SET ROLE api_search, api_counting or api_public, and that role's grants apply.
ALTER ROLE middleware NOINHERIT;

-- Per-role limits (schema/db/README.md). Connection limits apply to the login role, so
-- middleware's covers its three pools together. rebuild_job has no statement timeout: it
-- runs off-peak.
ALTER ROLE middleware    CONNECTION LIMIT 100;
ALTER ROLE clearinghouse CONNECTION LIMIT 5;
ALTER ROLE rebuild_job   CONNECTION LIMIT 10;
ALTER ROLE clearinghouse SET statement_timeout = '10s';
-- The api_* timeouts are recorded on the roles as documentation of each pool's limit, but
-- PostgreSQL applies role settings only at login, never on SET ROLE: each pool must run
-- SET statement_timeout itself after its SET ROLE.
ALTER ROLE api_public    SET statement_timeout = '2s';
ALTER ROLE api_search    SET statement_timeout = '5s';
ALTER ROLE api_counting  SET statement_timeout = '30s';

-- middleware may SET ROLE to each api_* role (SET) but never holds their privileges
-- without switching (no INHERIT). Granted only if missing, so a re-run prints no notice.
SELECT pg_catalog.format('GRANT %I TO middleware WITH INHERIT FALSE, SET TRUE', r)
FROM unnest(ARRAY['api_search', 'api_counting', 'api_public']) AS r
WHERE NOT pg_catalog.pg_has_role('middleware', r, 'SET')
   OR pg_catalog.pg_has_role('middleware', r, 'USAGE')
\gexec

-- deploy_migrations acts as the owner. The scripts change bdc_dp_owner's default
-- privileges, which needs its privileges (INHERIT) and SET ROLE to it (SET).
-- Granted only if missing, so a re-run prints no "already granted" notice.
SELECT 'GRANT bdc_dp_owner TO deploy_migrations WITH INHERIT TRUE, SET TRUE'
WHERE NOT (pg_catalog.pg_has_role('deploy_migrations', 'bdc_dp_owner', 'USAGE')
     AND pg_catalog.pg_has_role('deploy_migrations', 'bdc_dp_owner', 'SET'))
\gexec

-- A non-superuser administrator must be a member of bdc_dp_owner to create databases
-- owned by it. Creating a role makes the creator a member with only the ADMIN option, but
-- CREATE DATABASE ... OWNER needs SET, and dropping or altering the database needs
-- INHERIT (pg_has_role's USAGE).
SELECT 'GRANT bdc_dp_owner TO CURRENT_USER WITH INHERIT TRUE, SET TRUE'
WHERE NOT (SELECT rolsuper FROM pg_catalog.pg_roles WHERE rolname = CURRENT_USER)
  AND NOT (pg_catalog.pg_has_role(CURRENT_USER, 'bdc_dp_owner', 'USAGE')
       AND pg_catalog.pg_has_role(CURRENT_USER, 'bdc_dp_owner', 'SET'))
\gexec

-- ---------------------------------------------------------------------
-- Databases, owned by bdc_dp_owner. hm_index.sql names bdc_dp_hm_index in a grant, so
-- that name is required; metadata.sql names no database.
-- ---------------------------------------------------------------------
SELECT format('CREATE DATABASE %I OWNER bdc_dp_owner', d)
FROM unnest(ARRAY['bdc_dp_metadata', 'bdc_dp_hm_index']) AS d
WHERE NOT EXISTS (SELECT 1 FROM pg_catalog.pg_database WHERE datname = d)
\gexec

ALTER DATABASE bdc_dp_metadata OWNER TO bdc_dp_owner;
ALTER DATABASE bdc_dp_hm_index OWNER TO bdc_dp_owner;

-- Who may connect to which database. PUBLIC loses every database privilege, including
-- CONNECT and TEMPORARY; hm_index.sql grants TEMPORARY on bdc_dp_hm_index to api_counting.
-- A role without CONNECT on bdc_dp_hm_index cannot reach participant-level data at all.
REVOKE ALL ON DATABASE bdc_dp_metadata, bdc_dp_hm_index FROM PUBLIC;

-- CONNECT is checked against the login role when a session starts, so middleware needs it
-- on both databases itself: being NOINHERIT, it doesn't get it from the api_* roles. Once
-- connected it can read nothing until it switches role. The api_* grants record which
-- database each role belongs in; api_search never reaches bdc_dp_hm_index.
GRANT CONNECT ON DATABASE bdc_dp_metadata
  TO deploy_migrations, rebuild_job, middleware, api_search, api_counting, api_public, clearinghouse;
GRANT CONNECT ON DATABASE bdc_dp_hm_index
  TO deploy_migrations, rebuild_job, middleware, api_counting, api_public;
REVOKE CONNECT ON DATABASE bdc_dp_hm_index FROM api_search, clearinghouse;

-- Every deploy_migrations session in the two databases starts as SET ROLE bdc_dp_owner,
-- so whatever runs the scripts (psql, setup-db, the pipeline) creates objects owned by
-- bdc_dp_owner, and SECURITY DEFINER functions run with the owner's rights.
ALTER ROLE deploy_migrations IN DATABASE bdc_dp_metadata SET role = 'bdc_dp_owner';
ALTER ROLE deploy_migrations IN DATABASE bdc_dp_hm_index SET role = 'bdc_dp_owner';

-- Schema public needs nothing here: since PostgreSQL 15 it belongs to the database owner
-- (bdc_dp_owner) and PUBLIC can't create in it, and the schema scripts revoke it anyway.
