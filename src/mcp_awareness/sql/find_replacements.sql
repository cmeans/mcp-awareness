/* name: find_replacements */
/* mode: literal */
/* For each of these soft-deleted entries, the live one that took its place, if any: with
   the same source and logical_key, or the same alert, or the same preference.
   Params: owner_id, ids (array), three times
*/
SELECT old.id, live.id AS live_id
FROM entries old JOIN entries live
  ON live.owner_id = old.owner_id AND live.source = old.source
  AND live.logical_key = old.logical_key
WHERE old.owner_id = %s AND old.id = ANY(%s) AND live.deleted IS NULL
UNION ALL
SELECT old.id, live.id
FROM entries old JOIN entries live
  ON live.owner_id = old.owner_id AND live.type = old.type AND live.source = old.source
  AND live.data->>'alert_id' = old.data->>'alert_id'
WHERE old.owner_id = %s AND old.id = ANY(%s) AND old.type = 'alert' AND live.deleted IS NULL
UNION ALL
SELECT old.id, live.id
FROM entries old JOIN entries live
  ON live.owner_id = old.owner_id AND live.type = old.type
  AND live.data->>'key' = old.data->>'key' AND live.data->>'scope' = old.data->>'scope'
WHERE old.owner_id = %s AND old.id = ANY(%s) AND old.type = 'preference' AND live.deleted IS NULL
