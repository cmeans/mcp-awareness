/* name: update_intention_state */
/* mode: literal */
/* Update an intention entry's data (including state) and timestamp.
   add_entry_history records the values from before it, in the same transaction.
   Params: updated, data (jsonb), id, owner_id
*/
UPDATE entries SET updated = %s, data = %s::jsonb WHERE id = %s AND owner_id = %s
