/* name: insert_approval_request */
/* mode: literal */
/* Add a request with the owner's next number, unless too many are waiting.
   The caller holds the owner's advisory lock, so two requests can't get one number.
   Params: id, owner_id, owner_id, action, expires, owner_id, max_waiting
*/
INSERT INTO approval_requests (id, owner_id, number, action, expires, requested_by)
SELECT %s, %s,
       (SELECT COALESCE(MAX(number), 0) + 1 FROM approval_requests WHERE owner_id = %s),
       %s, %s, NULLIF(current_setting('app.caller', true), '')::jsonb
WHERE (SELECT COUNT(*) FROM approval_requests
       WHERE owner_id = %s AND state = 'waiting' AND expires > clock_timestamp()) < %s
RETURNING id, owner_id, number, action,
       CASE WHEN state = 'waiting' AND expires <= clock_timestamp() THEN 'expired'
            ELSE state END AS state,
       created, expires, requested_by, decided, decided_by
