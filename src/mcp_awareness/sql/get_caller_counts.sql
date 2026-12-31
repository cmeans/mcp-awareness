/* name: get_caller_counts */
/* mode: literal */
/* Count one owner's tool calls since a time, per caller, most first. The caller
   is NULL when it isn't known, and so is
   the size of the replies if none was recorded. Params: owner_id, since
*/
SELECT platform AS caller, COUNT(*) AS calls, SUM(reply_characters) AS reply_characters
  FROM tool_calls
 WHERE owner_id = %s AND timestamp >= %s
 GROUP BY platform
 ORDER BY calls DESC, platform
