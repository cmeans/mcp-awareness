/* name: switch_agent */
/* mode: literal */
/* Turn an agent off, or on again. Off twice keeps the first time.
   Params: true for off, owner_id, agent id
*/
UPDATE agents SET disabled = CASE WHEN %s THEN COALESCE(disabled, now()) END
WHERE owner_id = %s AND id = %s
