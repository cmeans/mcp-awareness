/* name: one_time_codes_state */
/* mode: literal */
/* Whether a user has set up codes, and until when approvals are stopped, if they are.
   Params: owner_id
*/
SELECT secret IS NOT NULL AS codes_set_up,
       CASE WHEN locked_until > now() THEN locked_until END AS approvals_locked_until
FROM one_time_codes
WHERE owner_id = %s
