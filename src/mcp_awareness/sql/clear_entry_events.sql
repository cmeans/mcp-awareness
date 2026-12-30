/* name: clear_entry_events */
/* mode: literal */
/* Delete an owner's record of who changed what. After the entries: deleting those adds rows.
   Params: owner_id
*/
DELETE FROM entry_events WHERE owner_id = %s
