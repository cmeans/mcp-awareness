/* name: get_approval_requests */
/* mode: literal */
/* An owner's requests, newest first; one of them if an id is given.
   Params: owner_id, id or NULL, id or NULL, limit, offset
*/
SELECT id, owner_id, number, action,
       CASE WHEN state = 'waiting' AND expires <= clock_timestamp() THEN 'expired'
            ELSE state END AS state,
       created, expires, requested_by, decided, decided_by
FROM approval_requests
WHERE owner_id = %s AND (%s::text IS NULL OR id = %s)
ORDER BY number DESC
LIMIT %s OFFSET %s
