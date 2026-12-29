/* name: agent_key_active */
/* mode: literal */
/* The agent a key names, if the key is neither revoked nor expired.
   "stale" says whether last_used is due for an update.
   Params: key id, owner_id
*/
SELECT agent,
       (last_used IS NULL OR last_used < now() - interval '5 minutes') AS stale
FROM agent_keys
WHERE id = %s AND owner_id = %s AND revoked IS NULL AND expires > now()
