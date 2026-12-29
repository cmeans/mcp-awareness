/* name: agent_enabled */
/* mode: literal */
/* One row if the agent isn't disabled.
   Params: agent id, owner_id
*/
SELECT 1 FROM agents WHERE id = %s AND owner_id = %s AND disabled IS NULL
