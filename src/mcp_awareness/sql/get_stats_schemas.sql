/* name: get_stats_schemas */
/* mode: literal */
/* Each schema version the owner can use (their own and _system's), with how many of
   the owner's records reference it. A version both of them have is listed once. FULL
   JOIN: records whose schema is gone (a bulk delete, a restored record) are listed too.
   Params: owner_id, owner_id
*/
SELECT family, version, COALESCE(r.cnt, 0) AS cnt
FROM (
    SELECT DISTINCT data->>'family' AS family, data->>'version' AS version
    FROM entries
    WHERE type = 'schema' AND owner_id IN (%s, '_system') AND deleted IS NULL
) s
FULL JOIN (
    SELECT data->>'schema_ref' AS family, data->>'schema_version' AS version, COUNT(*) AS cnt
    FROM entries
    WHERE type = 'record' AND owner_id = %s AND deleted IS NULL
    GROUP BY 1, 2
) r USING (family, version)
ORDER BY cnt DESC, family, version
