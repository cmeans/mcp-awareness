/* name: entries_to_restore */
/* mode: templated */
/* The soft-deleted entries to restore, locked until they are. Schemas come first, because
   records need theirs. Then the last one deleted, so it's the one that gets a logical_key
   several of them had.
   {{which}} — "id = (id)", or "tags @> (tag)::jsonb" repeated per tag with AND logic
   Params: owner_id, ...values for which
*/
SELECT id, type, source, logical_key,
 data->>'schema_ref' AS schema_ref, data->>'schema_version' AS schema_version,
 COALESCE((data->>'_original_expires')::timestamptz <= now(), false) AS past_expiry
FROM entries
WHERE owner_id = %s AND deleted IS NOT NULL AND {which}
ORDER BY type = 'schema' DESC, deleted DESC, id
FOR UPDATE
