/* name: protect_server_made_database */
/* mode: literal */
/* What only the migrations make: row-level security with its policies, and the user for shared
   schemas. create_tables makes the rest. mcp-awareness-migrate runs this on a database the
   server made, and then counts it as migrated. Running it again does no harm.
   A migration that changes a policy or adds a table changes this too
   (tests/test_server_made_database.py compares the two kinds of database).
   No params.
*/
DO $do$
DECLARE
    mine CONSTANT TEXT := $q$owner_id = current_setting('app.current_user', true)$q$;
    t TEXT;
    p TEXT;
BEGIN
    FOREACH t IN ARRAY ARRAY[
        'entries', 'reads', 'read_totals', 'actions', 'embeddings', 'tool_calls', 'agents',
        'agent_keys', 'entry_events', 'approval_requests', 'site_sessions', 'one_time_codes'
    ] LOOP
        EXECUTE format(
            'ALTER TABLE %I ENABLE ROW LEVEL SECURITY, FORCE ROW LEVEL SECURITY', t);
        FOREACH p IN ARRAY ARRAY[
            'owner_isolation', 'owner_insert', 'owner_delete', 'owner_decide', 'key_lookup',
            'session_lookup', 'session_end', 'cleanup_lookup'
        ] LOOP
            EXECUTE format('DROP POLICY IF EXISTS %I ON %I', p, t);
        END LOOP;
    END LOOP;

    FOREACH t IN ARRAY ARRAY[
        'reads', 'read_totals', 'actions', 'embeddings', 'tool_calls', 'agents', 'agent_keys'
    ] LOOP
        EXECUTE format('CREATE POLICY owner_isolation ON %I USING (%s)', t, mine);
    END LOOP;
    /* Everyone may read the shared schemas. */
    EXECUTE format(
        'CREATE POLICY owner_isolation ON entries USING (%s OR (%s)) WITH CHECK (%s)',
        mine, $q$owner_id = '_system' AND type = 'schema'$q$, mine);
    EXECUTE format(
        'CREATE POLICY owner_isolation ON one_time_codes USING (%s) WITH CHECK (%s)', mine, mine);

    FOREACH t IN ARRAY ARRAY[
        'entries', 'reads', 'read_totals', 'actions', 'embeddings', 'tool_calls', 'agents',
        'agent_keys', 'entry_events', 'site_sessions'
    ] LOOP
        EXECUTE format('CREATE POLICY owner_insert ON %I FOR INSERT WITH CHECK (%s)', t, mine);
    END LOOP;

    /* These can't be changed, or only in one way. */
    FOREACH t IN ARRAY ARRAY['entry_events', 'approval_requests', 'site_sessions'] LOOP
        EXECUTE format('CREATE POLICY owner_isolation ON %I FOR SELECT USING (%s)', t, mine);
        EXECUTE format('CREATE POLICY owner_delete ON %I FOR DELETE USING (%s)', t, mine);
    END LOOP;
    EXECUTE format(
        'CREATE POLICY owner_insert ON approval_requests FOR INSERT WITH CHECK (%s AND %s)',
        mine, $q$state = 'waiting'$q$);
    EXECUTE format(
        'CREATE POLICY owner_decide ON approval_requests FOR UPDATE USING (%s AND %s)'
        ' WITH CHECK (%s)', mine, $q$state = 'waiting'$q$, mine);

    /* Before the server knows the owner, it finds a key or a session by its hash. */
    CREATE POLICY key_lookup ON agent_keys FOR SELECT
        USING (key_hash = current_setting('app.key_hash', true));
    CREATE POLICY session_lookup ON site_sessions FOR SELECT
        USING (token_hash = current_setting('app.session_hash', true));
    CREATE POLICY session_end ON site_sessions FOR DELETE
        USING (token_hash = current_setting('app.session_hash', true));

    /* The background cleanup looks up whose old rows there are. */
    FOREACH t IN ARRAY ARRAY['reads', 'tool_calls'] LOOP
        EXECUTE format(
            'CREATE POLICY cleanup_lookup ON %I FOR SELECT USING (%s)',
            t, $q$current_setting('app.cleanup', true) = 'on'$q$);
    END LOOP;
    EXECUTE format(
        'CREATE POLICY cleanup_lookup ON %I FOR SELECT USING (%s)', 'entries',
        $q$current_setting('app.cleanup', true) = 'on' AND type = 'preference'
           AND data->>'key' = 'auto_cleanup'$q$);

    INSERT INTO users (id, display_name) VALUES ('_system', 'System-managed schemas')
    ON CONFLICT (id) DO NOTHING;
END
$do$;
