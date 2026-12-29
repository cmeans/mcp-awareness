/* name: agent_key_owner */
/* mode: literal */
/* The user a key belongs to, if the key is neither revoked nor expired
   and the user isn't marked deleted. Check the agent next, with agent_enabled.
   No owner filter: the owner is what this finds. Under row-level security only the
   row with this hash is visible (policy key_lookup).
   "stale" says whether last_used is due for an update.
   Params: SHA-256 hash of the key
*/
SELECT id, owner_id, agent_id,
       (last_used IS NULL OR last_used < now() - interval '5 minutes') AS stale
FROM agent_keys
WHERE key_hash = %s AND revoked IS NULL AND expires > now()
  AND NOT EXISTS (
      SELECT 1 FROM users WHERE users.id = agent_keys.owner_id AND users.deleted IS NOT NULL
  )
