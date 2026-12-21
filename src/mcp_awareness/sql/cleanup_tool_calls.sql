/* name: cleanup_tool_calls */
/* mode: literal */
/* Delete one owner's tool-call rows older than a cutoff (90-day retention).
   Params: cutoff, owner_id
*/
DELETE FROM tool_calls WHERE timestamp < %s AND owner_id = %s
