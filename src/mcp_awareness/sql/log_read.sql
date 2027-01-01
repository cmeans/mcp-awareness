/* name: log_read */
/* mode: literal */
/* Log that entries were read, except those the same reader read in the last hour.
   In the order of their ids, so that two calls can't wait for each other's totals.
   Params: owner_id, platform, tool_used, entry_ids, owner_id, platform, since
*/
INSERT INTO reads (owner_id, entry_id, platform, tool_used)
SELECT %s, read.id, %s, %s FROM unnest(%s::text[]) AS read(id)
WHERE NOT EXISTS (
    SELECT 1 FROM read_totals t
    WHERE t.entry_id = read.id AND t.owner_id = %s
      AND t.reader = COALESCE(%s, '') AND t.last_read > %s
)
ORDER BY read.id
