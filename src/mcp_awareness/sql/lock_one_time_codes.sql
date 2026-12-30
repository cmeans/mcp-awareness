/* name: lock_one_time_codes */
/* mode: literal */
/* A user's codes, locked until the transaction ends; an empty row if there are none yet.
   Params: owner_id
*/
INSERT INTO one_time_codes (owner_id) VALUES (%s)
ON CONFLICT (owner_id) DO UPDATE SET owner_id = EXCLUDED.owner_id
RETURNING owner_id, secret, last_step, backup_codes, pending_secret, pending_expires,
          wrong_tries, locked_until
