/* name: get_tool_call_counts */
/* mode: literal */
/* Count one owner's tool calls since a time, per tool: list-mode calls,
   full calls, and calls to tools that have no mode. The size of the replies is NULL if none
   was recorded.
   Params: owner_id, since
*/
SELECT tool,
       COUNT(*) FILTER (WHERE mode = 'list') AS list_calls,
       COUNT(*) FILTER (WHERE mode = 'full') AS full_calls,
       COUNT(*) FILTER (WHERE mode IS NULL) AS other_calls,
       SUM(reply_characters) AS reply_characters
  FROM tool_calls
 WHERE owner_id = %s AND timestamp >= %s
 GROUP BY tool
 ORDER BY tool
