/* name: list_agents */
/* mode: literal */
/* A user's agents with their keys, newest key first. Never the keys themselves, nor their
   hashes. "state" is what a request with the key would get if its agent is on.
   Params: owner_id, agent id twice (null for all of them)
*/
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
       ) AS keys
FROM agents a LEFT JOIN agent_keys k ON k.owner_id = a.owner_id AND k.agent_id = a.id
WHERE a.owner_id = %s AND (%s::text IS NULL OR a.id = %s)
GROUP BY a.id
ORDER BY a.name
