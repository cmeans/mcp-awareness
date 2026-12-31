/* name: list_agents */
/* mode: literal */
/* A user's agents with their keys, newest key first. Never the keys themselves, nor their
   hashes. "state" is what a request with the key would get if its agent is on.
   "changes" counts the entries an agent added, changed and deleted in the last 30 days, each
   once however often it changed. Statuses don't count: entry_events has none.
   Params: owner_id twice, agent id twice (null for all of them)
*/
WITH c AS MATERIALIZED (  -- read once, however many agents there are
    SELECT caller->>'id' AS name,
           jsonb_build_object(
               'added', COUNT(DISTINCT entry_id) FILTER (WHERE op = 'create'),
               'changed', COUNT(DISTINCT entry_id) FILTER (WHERE op = 'update'),
               'deleted', COUNT(DISTINCT entry_id) FILTER (WHERE op = 'delete')
           ) AS changes
    FROM entry_events
    WHERE owner_id = %s AND timestamp > now() - interval '30 days' AND caller->>'basis' = 'key'
    GROUP BY caller->>'id'
)
SELECT a.id, a.name, a.kind, a.created, a.disabled,
       COALESCE(
           jsonb_agg(
               jsonb_build_object(
                   'id', k.id,
                   'state', CASE WHEN k.revoked IS NOT NULL THEN 'canceled'
                                 WHEN k.expires <= now() THEN 'expired'
                                 ELSE 'working' END,
                   'created', k.created,
                   'expires', k.expires,
                   'canceled', k.revoked,
                   'last_used', k.last_used
               ) ORDER BY k.created DESC, k.id
           ) FILTER (WHERE k.id IS NOT NULL),
           '[]'
       ) AS keys,
       COALESCE(c.changes, '{"added": 0, "changed": 0, "deleted": 0}') AS changes
FROM agents a LEFT JOIN agent_keys k ON k.owner_id = a.owner_id AND k.agent_id = a.id
    LEFT JOIN c ON c.name = a.name
WHERE a.owner_id = %s AND (%s::text IS NULL OR a.id = %s)
GROUP BY a.id, c.changes
ORDER BY a.name
