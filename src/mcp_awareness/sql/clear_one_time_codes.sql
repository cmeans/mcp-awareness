/* name: clear_one_time_codes */
/* mode: literal */
/* Delete a user's codes. Params: owner_id */
DELETE FROM one_time_codes WHERE owner_id = %s
