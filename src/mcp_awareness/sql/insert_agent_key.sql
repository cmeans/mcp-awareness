/* name: insert_agent_key */
/* mode: literal */
/* Store a new key's record. Only its hash is kept.
   Params: id, key_hash, owner_id, agent_id, days it lasts
*/
INSERT INTO agent_keys (id, key_hash, owner_id, agent_id, expires)
VALUES (%s, %s, %s, %s, now() + make_interval(days => %s))
