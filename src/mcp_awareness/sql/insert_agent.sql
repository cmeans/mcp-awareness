/* name: insert_agent */
/* mode: literal */
/* Register an agent. No row comes back if the user has one with this name, or too
   many.
   Params: id, owner_id, name, kind, owner_id, the most agents a user can have
*/
INSERT INTO agents (id, owner_id, name, kind) SELECT %s, %s, %s, %s WHERE (SELECT count(*) FROM agents WHERE owner_id = %s) < %s
ON CONFLICT (owner_id, name) DO NOTHING
RETURNING id
