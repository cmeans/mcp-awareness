/* name: update_one_time_codes */
/* mode: literal */
/* Save a user's codes, after lock_one_time_codes.
   Params: secret, last_step, backup_codes (JSON), pending_secret, pending_expires,
           wrong_tries, locked_until, owner_id
*/
UPDATE one_time_codes
SET secret = %s, last_step = %s, backup_codes = %s::jsonb, pending_secret = %s,
    pending_expires = %s, wrong_tries = %s, locked_until = %s
WHERE owner_id = %s
