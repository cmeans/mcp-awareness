/* name: cleanup_reads */
/* mode: literal */
/* Delete one batch of an owner's reads before a cutoff, leaving out those that another
   server is deleting. Their totals stay, in read_totals.
   Params: owner_id, cutoff, batch size
*/
DELETE FROM reads WHERE id = ANY(ARRAY(
    SELECT id FROM reads WHERE owner_id = %s AND timestamp < %s
    ORDER BY timestamp LIMIT %s FOR UPDATE SKIP LOCKED
))
