/* name: clear_read_totals */
/* mode: literal */
/* Delete all read totals for a given owner. Params: owner_id */
DELETE FROM read_totals WHERE owner_id = %s
