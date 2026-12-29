/* name: touch_agent_key */
/* mode: literal */
/* Record that a key was just used. Skips the row if another request holds it.
   Params: key id, owner_id
*/
UPDATE agent_keys SET last_used = now()
WHERE id = (
    SELECT id FROM agent_keys WHERE id = %s AND owner_id = %s FOR UPDATE SKIP LOCKED
)
