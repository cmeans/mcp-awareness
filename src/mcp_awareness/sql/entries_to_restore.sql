/* name: entries_to_restore */
/* mode: templated */
/* The soft-deleted entries to restore, the last one deleted first: it's the one that
   comes back if several were the same thing, such as by their logical_key.
   {{which}} — "id = (id)", or "tags @> (tag)::jsonb" repeated per tag with AND logic
   Params: owner_id, ...values for which
*/
SELECT id, type, source, logical_key,
 data->>'schema_ref' AS schema_ref, data->>'schema_version' AS schema_version,
 data->>'alert_id' AS alert_id, data->>'key' AS key, data->>'scope' AS scope,
 COALESCE((data->>'_original_expires')::timestamptz <= now(), false) AS past_expiry
FROM entries
WHERE owner_id = %s AND deleted IS NOT NULL AND {which}
ORDER BY deleted DESC, id
