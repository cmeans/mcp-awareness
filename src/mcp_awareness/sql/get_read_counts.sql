/* name: get_read_counts */
/* mode: literal */
/* Get read count and last read timestamp per entry for list mode enrichment.
   Params: owner_id, entry_ids
*/
SELECT entry_id, SUM(read_count)::bigint AS read_count, MAX(last_read) AS last_read
FROM read_totals WHERE owner_id = %s AND entry_id = ANY(%s) GROUP BY entry_id
