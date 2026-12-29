/* name: select_entry_for_update */
/* mode: literal */
/* Read an entry and lock it, so that nothing else changes it before this transaction ends.
   NO KEY: adding a row that refers to the entry (reads, actions, embeddings) needn't wait.
   Params: owner_id, id
*/
SELECT * FROM entries WHERE owner_id = %s AND id = %s AND deleted IS NULL FOR NO KEY UPDATE
