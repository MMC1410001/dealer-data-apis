-- One-time setup for cart recommendations. Run as an admin on the target DB (dev first):
--   psql "<admin dsn>" -v pw="'<password>'" -f sql/cart_recs_setup.sql
-- Creates schema cart_recs and login cart_recs_user, privileged on that schema only.
-- Nothing in public is created, altered or written. Tables are created by
-- src/cart_recs/load.py on the first load, owned by cart_recs_user.

DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'cart_recs_user') THEN
    CREATE ROLE cart_recs_user LOGIN;
  END IF;
END $$;
ALTER ROLE cart_recs_user PASSWORD :pw;
ALTER ROLE cart_recs_user SET search_path = cart_recs;

CREATE SCHEMA IF NOT EXISTS cart_recs AUTHORIZATION cart_recs_user;

DO $$ BEGIN
  EXECUTE format('GRANT CONNECT ON DATABASE %I TO cart_recs_user', current_database());
END $$;
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM cart_recs_user;
