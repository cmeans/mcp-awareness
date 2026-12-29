/* name: link_oauth_identity_by_id */
/* mode: literal */
/* Link an OAuth identity to the user with this id, unless it's linked already.
   Params: oauth_subject, oauth_issuer, user_id */
UPDATE users
SET oauth_subject = %s, oauth_issuer = %s, updated = now()
WHERE id = %s AND oauth_subject IS NULL AND deleted IS NULL
RETURNING id
