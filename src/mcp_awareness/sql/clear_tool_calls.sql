/* name: clear_tool_calls */
/* mode: literal */
/* Delete all tool-call rows for a given owner. Params: owner_id */
DELETE FROM tool_calls WHERE owner_id = %s
