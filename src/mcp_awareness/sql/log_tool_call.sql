/* name: log_tool_call */
/* mode: literal */
/* Record one MCP tool call.
   Params: owner_id, tool, mode (list, full or NULL), platform (the caller's name, or NULL)
*/
INSERT INTO tool_calls (owner_id, tool, mode, platform) VALUES (%s, %s, %s, %s)
