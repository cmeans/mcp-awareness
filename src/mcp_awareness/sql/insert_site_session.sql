/* name: insert_site_session */
/* mode: literal */
/* Sign a browser in. Params: SHA-256 hash of its cookie, owner_id, expires */
INSERT INTO site_sessions (token_hash, owner_id, expires, authenticated) VALUES (%s, %s, %s, %s)
