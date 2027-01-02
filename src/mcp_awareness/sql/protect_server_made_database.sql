/* name: protect_server_made_database */
/* mode: literal */
/* What only the migrations make: row-level security with its policies. create_tables makes the
   rest. mcp-awareness-migrate runs this on a database the server made, and then counts it as
   migrated. Running it again does no harm.
   A migration that changes a policy or adds a table changes this too
   (tests/test_server_made_database.py compares the two kinds of database).
   One transaction per table, so that it can't get into a deadlock with a running server. That
   needs a connection in autocommit mode. entries comes last: once it has row-level
   security, the command takes the database for a finished one.
   No params.
*/
DO $do$
DECLARE
    mine CONSTANT TEXT := $q$owner_id = current_setting('app.current_user', true)$q$;
    waiting CONSTANT TEXT := $q$state = 'waiting'$q$;
    by_session CONSTANT TEXT := $q$token_hash = current_setting('app.session_hash', true)$q$;
    cleanup CONSTANT TEXT := $q$current_setting('app.cleanup', true) = 'on'$q$;
    t TEXT;
    p TEXT;
BEGIN
    FOREACH t IN ARRAY ARRAY[
        'reads', 'read_totals', 'actions', 'embeddings', 'tool_calls', 'agents', 'agent_keys',
        'entry_events', 'entry_history', 'approval_requests', 'site_sessions', 'one_time_codes',
        'entries'
    ] LOOP
        EXECUTE format(
            'ALTER TABLE %I ENABLE ROW LEVEL SECURITY, FORCE ROW LEVEL SECURITY', t);
        FOREACH p IN ARRAY ARRAY[
            'owner_isolation', 'owner_insert', 'owner_delete', 'owner_decide', 'key_lookup',
            'session_lookup', 'session_end', 'cleanup_lookup'
        ] LOOP
            EXECUTE format('DROP POLICY IF EXISTS %I ON %I', p, t);
        END LOOP;

        /* Whose rows there are to see and change. */
        IF t IN ('entry_events', 'entry_history', 'approval_requests', 'site_sessions') THEN
            /* These can't be changed, or only in one way. */
            EXECUTE format('CREATE POLICY owner_isolation ON %I FOR SELECT USING (%s)', t, mine);
            EXECUTE format('CREATE POLICY owner_delete ON %I FOR DELETE USING (%s)', t, mine);
        ELSIF t = 'one_time_codes' THEN
            EXECUTE format(
                'CREATE POLICY owner_isolation ON %I USING (%s) WITH CHECK (%s)', t, mine, mine);
        ELSIF t = 'entries' THEN
            /* Everyone may read the shared schemas. */
            EXECUTE format(
                'CREATE POLICY owner_isolation ON %I USING (%s OR (%s)) WITH CHECK (%s)',
                t, mine, $q$owner_id = '_system' AND type = 'schema'$q$, mine);
        ELSE
            EXECUTE format('CREATE POLICY owner_isolation ON %I USING (%s)', t, mine);
        END IF;

        IF t = 'approval_requests' THEN
            EXECUTE format(
                'CREATE POLICY owner_insert ON %I FOR INSERT WITH CHECK (%s AND %s)',
                t, mine, waiting);
            EXECUTE format(
                'CREATE POLICY owner_decide ON %I FOR UPDATE USING (%s AND %s) WITH CHECK (%s)',
                t, mine, waiting, mine);
        ELSIF t <> 'one_time_codes' THEN
            EXECUTE format('CREATE POLICY owner_insert ON %I FOR INSERT WITH CHECK (%s)', t, mine);
        END IF;

        /* Before the server knows the owner, it finds a key or a session by its hash. */
        IF t = 'agent_keys' THEN
            EXECUTE format(
                'CREATE POLICY key_lookup ON %I FOR SELECT USING (%s)',
                t, $q$key_hash = current_setting('app.key_hash', true)$q$);
        ELSIF t = 'site_sessions' THEN
            EXECUTE format(
                'CREATE POLICY session_lookup ON %I FOR SELECT USING (%s)', t, by_session);
            EXECUTE format('CREATE POLICY session_end ON %I FOR DELETE USING (%s)', t, by_session);
        /* The background cleanup looks up whose old rows there are. */
        ELSIF t IN ('reads', 'tool_calls') THEN
            EXECUTE format('CREATE POLICY cleanup_lookup ON %I FOR SELECT USING (%s)', t, cleanup);
        ELSIF t = 'entries' THEN
            EXECUTE format(
                'CREATE POLICY cleanup_lookup ON %I FOR SELECT USING (%s AND %s)', t, cleanup,
                $q$type = 'preference' AND data->>'key' = 'auto_cleanup'$q$);
        END IF;
        COMMIT;
    END LOOP;
END
$do$;
