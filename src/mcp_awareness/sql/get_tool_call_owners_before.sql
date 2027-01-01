/* name: get_tool_call_owners_before */
/* mode: literal */
/* Find the owners who have tool-call rows older than a cutoff, for the
   background cleanup. Runs without an owner context, like
   get_cleanup_opted_in_owners: the policy cleanup_lookup shows the rows.
   Params: cutoff
*/
SELECT DISTINCT owner_id FROM tool_calls WHERE timestamp < %s
