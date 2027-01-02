/* name: add_entry_history */
/* mode: literal */
/* Record an edit: a row with the values from before it. An entry that was last edited by a
   release before 0.24 still has its old versions in data.changelog. They're moved here first,
   so that the rows stay in order. That needs the ORDER BY, even if it works without. The caller then saves the entry without them.
   Params: owner_id, id, owner_id, id, change (jsonb)
*/
INSERT INTO entry_history (owner_id, entry_id, change)
SELECT %s, %s, change FROM (
    SELECT 1 AS part, old.number, old.change
    FROM entries e, jsonb_array_elements(
        CASE WHEN jsonb_typeof(e.data->'changelog') = 'array'
        THEN e.data->'changelog' ELSE '[]' END
    ) WITH ORDINALITY AS old(change, number)
    WHERE e.owner_id = %s AND e.id = %s
    UNION ALL
    SELECT 2, 1, %s::jsonb
) changes
ORDER BY part, number
