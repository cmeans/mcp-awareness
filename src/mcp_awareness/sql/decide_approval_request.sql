/* name: decide_approval_request */
/* mode: literal */
/* Record the answer to a request that is still waiting. Of two answers at once, the
   second finds it no longer waiting and changes nothing.
   Params: state, owner_id, id
*/
UPDATE approval_requests
SET state = %s, decided = clock_timestamp(),
    decided_by = NULLIF(current_setting('app.caller', true), '')::jsonb
WHERE owner_id = %s AND id = %s AND state = 'waiting' AND expires > clock_timestamp()
RETURNING id, owner_id, number, action,
       CASE WHEN state = 'waiting' AND expires <= clock_timestamp() THEN 'expired'
            ELSE state END AS state,
       created, expires, requested_by, decided, decided_by
