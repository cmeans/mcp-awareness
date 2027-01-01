/* name: get_read_owners_before */
/* mode: literal */
/* Find the owners of the oldest reads before a cutoff, for the background cleanup.
   Looks at one batch only: there can be millions. Runs without an owner context, like
   get_cleanup_opted_in_owners: the policy cleanup_lookup shows the rows.
   Params: cutoff, batch size
*/
SELECT DISTINCT owner_id FROM (
    SELECT owner_id FROM reads WHERE timestamp < %s ORDER BY timestamp LIMIT %s
) oldest
