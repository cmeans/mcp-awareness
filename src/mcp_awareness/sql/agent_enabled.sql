/* name: agent_enabled */
/* mode: literal */
/* The agent's name, if it isn't disabled.
   Params: agent id, owner_id
*/
SELECT name FROM agents WHERE id = %s AND owner_id = %s AND disabled IS NULL
