/* name: delete_site_session */
/* mode: literal */
/* Sign a browser out: whoever has the cookie may end its session. Under row-level
   security only the row with this hash is visible (policy session_end).
   Params: SHA-256 hash of the cookie
*/
DELETE FROM site_sessions /* semgrep:allow awareness-sql-missing-owner-id */
WHERE token_hash = %s
