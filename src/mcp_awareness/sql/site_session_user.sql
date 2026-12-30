/* name: site_session_user */
/* mode: literal */
/* The user signed in with a cookie, if the session hasn't expired and the user still exists.
   No owner filter: the owner is what this finds. Under row-level security only the
   row with this hash is visible (policy session_lookup).
   Params: SHA-256 hash of the cookie
*/
SELECT s.owner_id, u.display_name, u.email,
       s.authenticated
FROM site_sessions s JOIN users u ON u.id = s.owner_id AND u.deleted IS NULL
WHERE s.token_hash = %s AND s.expires > now()
