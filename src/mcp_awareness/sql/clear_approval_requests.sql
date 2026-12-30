/* name: clear_approval_requests */
/* mode: literal */
/* Delete all of an owner's approval requests. Params: owner_id */
DELETE FROM approval_requests WHERE owner_id = %s
