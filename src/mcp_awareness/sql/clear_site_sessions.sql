/* name: clear_site_sessions */
/* mode: literal */
/* Delete all of an owner's sessions. Params: owner_id */
DELETE FROM site_sessions WHERE owner_id = %s
