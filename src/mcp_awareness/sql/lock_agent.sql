/* name: lock_agent */
/* mode: literal */
/* One of a user's agents, locked until the transaction ends.
   Params: owner_id, agent id
*/
SELECT id, name, disabled FROM agents WHERE owner_id = %s AND id = %s FOR UPDATE
