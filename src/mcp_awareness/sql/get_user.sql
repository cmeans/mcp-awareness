/* name: get_user */
/* mode: literal */
/* Get a user by ID. Params: user_id */
SELECT id, email, display_name, timezone, oauth_subject, oauth_issuer, created FROM users WHERE id = %s AND deleted IS NULL
