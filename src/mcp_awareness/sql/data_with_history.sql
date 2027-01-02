/* name: data_with_history */
/* mode: literal */
/* An entry's data with its old versions in 'changelog', oldest first: a part of query_entries
   and get_deleted, which call the entry "page". What's in data.changelog itself was written
   by a release before 0.24, and is newer than the rows, or there are none.
   No params.
*/
COALESCE((
    SELECT jsonb_set(
        page.data, '{changelog}',
        jsonb_agg(h.change ORDER BY h.id) || COALESCE(page.data->'changelog', '[]'))
    FROM entry_history h
    WHERE h.owner_id = page.owner_id AND h.entry_id = page.id
    HAVING COUNT(*) > 0
), page.data)
