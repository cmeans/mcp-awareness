/* name: delete_expired_site_sessions */
/* mode: literal */
/* Delete an owner's sessions that have ended. Params: owner_id */
DELETE FROM site_sessions WHERE owner_id = %s AND expires <= now()
