/* name: create_tables */
/* mode: templated */
/* DDL for all tables: users, entries, reads, read_totals, actions, embeddings, tool_calls, agents,
   agent_keys, entry_events, entry_history, approval_requests, site_sessions,
   one_time_codes.
   Creates tables, indexes (B-tree, GIN, HNSW), and the pgvector extension.
   {{default_owner}} — escaped default owner ID for column DEFAULT values
   {{embedding_dimensions}} — vector dimension for the embeddings VECTOR column
*/
CREATE TABLE IF NOT EXISTS users (
    id              TEXT PRIMARY KEY,
    email           TEXT,
    canonical_email TEXT UNIQUE,
    email_verified  BOOLEAN NOT NULL DEFAULT FALSE,
    phone           TEXT,
    phone_verified  BOOLEAN NOT NULL DEFAULT FALSE,
    password_hash   TEXT,
    display_name    TEXT,
    timezone        TEXT DEFAULT 'UTC',
    preferences     JSONB NOT NULL DEFAULT '{{}}'::jsonb,
    oauth_subject   TEXT,
    oauth_issuer    TEXT,
    created         TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated         TIMESTAMPTZ,
    deleted         TIMESTAMPTZ
);
/* Ensure OAuth columns exist on tables created before migration i4d5e6f7g8h9 */
ALTER TABLE users ADD COLUMN IF NOT EXISTS oauth_subject TEXT;
ALTER TABLE users ADD COLUMN IF NOT EXISTS oauth_issuer TEXT;
CREATE UNIQUE INDEX IF NOT EXISTS ix_users_oauth_identity
    ON users (oauth_issuer, oauth_subject) WHERE oauth_issuer IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_users_oauth_subject
    ON users (oauth_subject) WHERE oauth_subject IS NOT NULL;

CREATE TABLE IF NOT EXISTS entries (
    id       TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL DEFAULT {default_owner},
    type     TEXT NOT NULL,
    source   TEXT NOT NULL,
    created  TIMESTAMPTZ NOT NULL,
    updated  TIMESTAMPTZ,
    expires  TIMESTAMPTZ,
    deleted  TIMESTAMPTZ,
    tags     JSONB NOT NULL DEFAULT '[]',
    data     JSONB NOT NULL DEFAULT '{{}}'::jsonb,
    logical_key TEXT,
    language regconfig NOT NULL DEFAULT 'simple',
    tsv      tsvector GENERATED ALWAYS AS (
        setweight(to_tsvector(language, coalesce(data->>'description', '')), 'A') ||
        setweight(to_tsvector(language, coalesce(data->>'content', '')), 'B') ||
        setweight(to_tsvector(language, coalesce(data->>'goal', '')), 'B') ||
        setweight(to_tsvector(language, coalesce(translate(tags::text, '[]"', '   '), '')), 'C')
    ) STORED
);
/* Who changed each entry. Triggers, so no write path can be missed: they read the
   caller from app.caller, which the store sets in every transaction.
   Added only if missing, and before the indexes below: this takes the strongest lock on
   entries, and taking it after a weaker one could deadlock with a live server. */
DO $do$
BEGIN
    IF EXISTS (
        /* reads the catalog, no entries */
        SELECT 1 /* semgrep:allow awareness-sql-missing-owner-id */ FROM pg_trigger
        WHERE tgrelid = 'entries'::regclass AND tgname = 'entries_record_event'
    ) THEN
        RETURN;
    END IF;

    ALTER TABLE entries ADD COLUMN IF NOT EXISTS created_by JSONB;
    ALTER TABLE entries ADD COLUMN IF NOT EXISTS updated_by JSONB;

    CREATE FUNCTION record_entry_writer() RETURNS trigger LANGUAGE plpgsql AS $fn$
    BEGIN
        IF TG_OP = 'INSERT' THEN
            NEW.created_by := NULLIF(current_setting('app.caller', true), '')::jsonb;
            NEW.updated_by := NULL;
            RETURN NEW;
        END IF;
        NEW.created_by := OLD.created_by;
        NEW.updated_by := OLD.updated_by;
        IF NEW.updated IS DISTINCT FROM OLD.updated THEN
            NEW.updated_by := NULLIF(current_setting('app.caller', true), '')::jsonb;
        END IF;
        RETURN NEW;
    END
    $fn$;

    CREATE FUNCTION record_entry_event() RETURNS trigger LANGUAGE plpgsql AS $fn$
    DECLARE
        entry entries%ROWTYPE;
        op TEXT;
    BEGIN
        IF TG_OP = 'DELETE' THEN
            entry := OLD;
            op := 'purge';
        ELSIF TG_OP = 'INSERT' THEN
            entry := NEW;
            op := 'create';
        ELSE
            entry := NEW;
            op := CASE
                WHEN NEW.deleted IS NOT NULL AND OLD.deleted IS NULL THEN 'delete'
                WHEN NEW.deleted IS NULL AND OLD.deleted IS NOT NULL THEN 'restore'
                WHEN (NEW.source, NEW.tags, NEW.data, NEW.language, NEW.expires, NEW.logical_key)
                     IS DISTINCT FROM
                     (OLD.source, OLD.tags, OLD.data, OLD.language, OLD.expires, OLD.logical_key)
                THEN 'update'
            END;
        END IF;
        IF op IS NOT NULL AND entry.type <> 'status' THEN
            INSERT INTO entry_events (owner_id, entry_id, op, caller)
            VALUES (entry.owner_id, entry.id, op,
                    NULLIF(current_setting('app.caller', true), '')::jsonb);
        END IF;
        RETURN NULL;
    END
    $fn$;

    CREATE TRIGGER entries_record_writer
        BEFORE INSERT OR UPDATE
        /* defines a trigger; semgrep:allow awareness-sql-missing-owner-id */
        ON entries
        FOR EACH ROW EXECUTE FUNCTION record_entry_writer();
    CREATE TRIGGER entries_record_event
        AFTER INSERT OR UPDATE OR DELETE
        /* defines a trigger; semgrep:allow awareness-sql-missing-owner-id */
        ON entries
        FOR EACH ROW EXECUTE FUNCTION record_entry_event();
END
$do$;
CREATE INDEX IF NOT EXISTS idx_entries_owner
    ON entries(owner_id);
CREATE INDEX IF NOT EXISTS idx_entries_owner_type
    ON entries(owner_id, type);
CREATE INDEX IF NOT EXISTS idx_entries_owner_source
    ON entries(owner_id, source);
CREATE INDEX IF NOT EXISTS idx_entries_owner_type_source
    ON entries(owner_id, type, source);
CREATE INDEX IF NOT EXISTS idx_entries_tags_gin
    ON entries USING GIN (tags);
CREATE UNIQUE INDEX IF NOT EXISTS idx_entries_source_logical_key
    ON entries(owner_id, source, logical_key)
    WHERE logical_key IS NOT NULL AND deleted IS NULL;
CREATE INDEX IF NOT EXISTS idx_entries_tsv
    ON entries USING GIN (tsv);
CREATE INDEX IF NOT EXISTS idx_entries_language
    ON entries(language) WHERE language != 'simple'::regconfig;

CREATE TABLE IF NOT EXISTS reads (
    id       SERIAL PRIMARY KEY,
    owner_id TEXT NOT NULL DEFAULT {default_owner},
    entry_id TEXT NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    timestamp TIMESTAMPTZ NOT NULL DEFAULT now(),
    platform TEXT,
    tool_used TEXT
);
CREATE INDEX IF NOT EXISTS idx_reads_owner ON reads(owner_id);
CREATE INDEX IF NOT EXISTS idx_reads_entry ON reads(entry_id);
CREATE INDEX IF NOT EXISTS idx_reads_timestamp ON reads(timestamp);

/* How often each entry was read by whom ('' if not known), and when last. Rows in reads are deleted after a while,
   and these stay. A trigger keeps them. */
CREATE TABLE IF NOT EXISTS read_totals (
    entry_id   TEXT NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    owner_id   TEXT NOT NULL,
    reader     TEXT NOT NULL,
    read_count BIGINT NOT NULL,
    last_read  TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (entry_id, owner_id, reader)
);
/* A server can start before the migration runs, so this counts the reads too. */
DO $do$
DECLARE
    forced BOOLEAN;
BEGIN
    IF EXISTS (
        /* reads the catalog, no entries */
        SELECT 1 /* semgrep:allow awareness-sql-missing-owner-id */ FROM pg_trigger
        WHERE tgrelid = 'reads'::regclass AND tgname = 'reads_count'
    ) THEN
        RETURN;
    END IF;

    /* Count the reads there are. Forced row-level security would hide them from a role that
       owns the tables but isn't a superuser. The lock keeps others from adding reads until
       the trigger is there. */
    LOCK TABLE reads IN ACCESS EXCLUSIVE MODE;
    SELECT /* the catalog's; semgrep:allow awareness-sql-missing-owner-id */
        relforcerowsecurity INTO forced FROM pg_class WHERE oid = 'reads'::regclass;
    IF forced THEN
        ALTER TABLE reads NO FORCE ROW LEVEL SECURITY;
    END IF;
    INSERT INTO read_totals (entry_id, owner_id, reader, read_count, last_read)
    SELECT entry_id, owner_id, COALESCE(platform, ''), COUNT(*), MAX(timestamp)
    FROM reads GROUP BY 1, 2, 3;
    IF forced THEN
        ALTER TABLE reads FORCE ROW LEVEL SECURITY;
    END IF;

    CREATE FUNCTION count_reads() RETURNS trigger LANGUAGE plpgsql AS $fn$
        BEGIN
            IF NOT EXISTS (SELECT owner_id FROM added) THEN
                RETURN NULL;
            END IF;
            /* One at a time for each owner. 0.23.0 and earlier log a call's reads one by one,
               in any order, so two calls could wait for each other's totals. */
            PERFORM pg_advisory_xact_lock(hashtextextended('reads:' || o.owner_id, 0))
            FROM (SELECT DISTINCT owner_id FROM added ORDER BY owner_id) o;
            INSERT INTO read_totals AS t (entry_id, owner_id, reader, read_count, last_read)
            SELECT entry_id, owner_id, COALESCE(platform, ''), COUNT(*), MAX(timestamp) FROM added
            GROUP BY 1, 2, 3
            ON CONFLICT (entry_id, owner_id, reader) DO UPDATE
                SET read_count = t.read_count + EXCLUDED.read_count,
                    last_read = GREATEST(t.last_read, EXCLUDED.last_read);
            RETURN NULL;
        END
    $fn$;
    CREATE TRIGGER reads_count AFTER INSERT ON reads
        REFERENCING NEW TABLE AS added
        FOR EACH STATEMENT EXECUTE FUNCTION count_reads();
END
$do$;

CREATE TABLE IF NOT EXISTS actions (
    id       SERIAL PRIMARY KEY,
    owner_id TEXT NOT NULL DEFAULT {default_owner},
    entry_id TEXT NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    timestamp TIMESTAMPTZ NOT NULL DEFAULT now(),
    platform TEXT,
    action   TEXT NOT NULL,
    detail   TEXT,
    tags     JSONB NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS idx_actions_owner ON actions(owner_id);
CREATE INDEX IF NOT EXISTS idx_actions_entry ON actions(entry_id);
CREATE INDEX IF NOT EXISTS idx_actions_timestamp ON actions(timestamp);
CREATE INDEX IF NOT EXISTS idx_actions_tags_gin ON actions USING GIN (tags);

CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS embeddings (
    id          SERIAL PRIMARY KEY,
    owner_id    TEXT NOT NULL DEFAULT {default_owner},
    entry_id    TEXT NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    model       TEXT NOT NULL,
    dimensions  INTEGER NOT NULL,
    text_hash   TEXT NOT NULL,
    embedding   VECTOR({embedding_dimensions}) NOT NULL,
    created     TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (entry_id, model)
);
CREATE INDEX IF NOT EXISTS idx_embeddings_owner
    ON embeddings(owner_id);
CREATE INDEX IF NOT EXISTS idx_embeddings_entry
    ON embeddings(entry_id);
CREATE INDEX IF NOT EXISTS idx_embeddings_vector_hnsw
    ON embeddings USING hnsw (embedding vector_cosine_ops)
    WITH (m = 16, ef_construction = 64);

CREATE TABLE IF NOT EXISTS tool_calls (
    id        BIGSERIAL PRIMARY KEY,
    owner_id  TEXT NOT NULL,
    tool      TEXT NOT NULL,
    mode      TEXT,
    timestamp TIMESTAMPTZ NOT NULL DEFAULT now(),
    platform  TEXT,
    reply_characters INTEGER
);
/* Tables made before 0.22.0 lack it. Added only if missing, since this takes the strongest lock. */
DO $do$
BEGIN
    IF NOT EXISTS (
        /* reads the catalog, no entries */
        SELECT 1 /* semgrep:allow awareness-sql-missing-owner-id */ FROM pg_attribute
        WHERE attrelid = 'tool_calls'::regclass AND attname = 'reply_characters'
    ) THEN
        ALTER TABLE tool_calls ADD COLUMN reply_characters INTEGER;
    END IF;
END
$do$;
CREATE INDEX IF NOT EXISTS idx_tool_calls_owner_timestamp
    ON tool_calls(owner_id, timestamp);

CREATE TABLE IF NOT EXISTS agents (
    id       TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    name     TEXT NOT NULL,
    kind     TEXT NOT NULL CHECK (kind IN ('human', 'ai-agent', 'service', 'script')),
    created  TIMESTAMPTZ NOT NULL DEFAULT now(),
    disabled TIMESTAMPTZ,
    UNIQUE (owner_id, name),
    UNIQUE (owner_id, id)
);

CREATE TABLE IF NOT EXISTS agent_keys (
    id        TEXT PRIMARY KEY,
    key_hash  TEXT NOT NULL UNIQUE,
    owner_id  TEXT NOT NULL,
    agent_id  TEXT NOT NULL,
    created   TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires   TIMESTAMPTZ NOT NULL,
    revoked   TIMESTAMPTZ,
    last_used TIMESTAMPTZ,
    FOREIGN KEY (owner_id, agent_id) REFERENCES agents (owner_id, id)
);
CREATE INDEX IF NOT EXISTS idx_agent_keys_owner_agent
    ON agent_keys(owner_id, agent_id);

/* One row per change to an entry, added by the trigger above. */
CREATE TABLE IF NOT EXISTS entry_events (
    id        BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    owner_id  TEXT NOT NULL,
    entry_id  TEXT NOT NULL,
    timestamp TIMESTAMPTZ NOT NULL DEFAULT now(),
    op        TEXT NOT NULL CHECK (op IN ('create', 'update', 'delete', 'restore', 'purge')),
    caller    JSONB
);
CREATE INDEX IF NOT EXISTS idx_entry_events_entry
    ON entry_events(owner_id, entry_id, id);

/* One row per edit of an entry, with the values from before it. */
CREATE TABLE IF NOT EXISTS entry_history (
    id       BIGINT GENERATED ALWAYS AS IDENTITY,
    owner_id TEXT NOT NULL,
    entry_id TEXT NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    change   JSONB NOT NULL,
    PRIMARY KEY (entry_id, id)
);

/* What agents asked the user to approve, and the answers. */
CREATE TABLE IF NOT EXISTS approval_requests (
    id           TEXT PRIMARY KEY,
    owner_id     TEXT NOT NULL,
    number       INTEGER NOT NULL,
    action       TEXT NOT NULL,
    state        TEXT NOT NULL DEFAULT 'waiting'
        CHECK (state IN ('waiting', 'approved', 'declined', 'canceled')),
    created      TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires      TIMESTAMPTZ NOT NULL,
    requested_by JSONB,
    decided      TIMESTAMPTZ,
    decided_by   JSONB,
    UNIQUE (owner_id, number)
);

/* Who is signed in on the site. Of the browser's cookie, only a hash is stored. */
CREATE TABLE IF NOT EXISTS site_sessions (
    token_hash TEXT PRIMARY KEY,
    owner_id   TEXT NOT NULL,
    created    TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires    TIMESTAMPTZ NOT NULL
);
ALTER TABLE site_sessions ADD COLUMN IF NOT EXISTS authenticated TIMESTAMPTZ;
CREATE INDEX IF NOT EXISTS idx_site_sessions_owner
    ON site_sessions(owner_id);

/* The codes a user approves requests with. The secrets are encrypted. */
CREATE TABLE IF NOT EXISTS one_time_codes (
    owner_id        TEXT PRIMARY KEY,
    secret          TEXT,
    last_step       BIGINT NOT NULL DEFAULT 0,
    backup_codes    JSONB NOT NULL DEFAULT '[]',
    pending_secret  TEXT,
    pending_expires TIMESTAMPTZ,
    wrong_tries     INTEGER NOT NULL DEFAULT 0,
    locked_until    TIMESTAMPTZ
);
