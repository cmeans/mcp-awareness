/* name: select_entry_for_update */
/* mode: literal */
/* Read an entry and lock it, so that nothing else changes it before this transaction ends.
   NO KEY: adding a row that refers to the entry (reads, actions, embeddings) needn't wait.
   Without the change history, which isn't saved with the entry (see add_entry_history).
   Params: owner_id, id
*/
SELECT id, type, source, tags, created, updated, expires, logical_key, language, created_by, updated_by, data - 'changelog' AS data
FROM entries WHERE owner_id = %s AND id = %s AND deleted IS NULL FOR NO KEY UPDATE
