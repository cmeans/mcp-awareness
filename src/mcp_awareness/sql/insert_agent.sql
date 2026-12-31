/* name: insert_agent */
/* mode: literal */
/* Register an agent. No row comes back if the user has one with this name.
   Params: id, owner_id, name, kind
*/
INSERT INTO agents (id, owner_id, name, kind) VALUES (%s, %s, %s, %s)
ON CONFLICT (owner_id, name) DO NOTHING
RETURNING id
