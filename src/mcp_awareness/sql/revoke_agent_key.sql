/* name: revoke_agent_key */
/* mode: literal */
/* Cancel a key. Twice keeps the first time.
   Params: owner_id, key id
*/
UPDATE agent_keys SET revoked = COALESCE(revoked, now())
WHERE owner_id = %s AND id = %s
RETURNING agent_id
