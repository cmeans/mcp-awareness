/* name: update_entry */
/* mode: literal */
/* Update an entry's mutable fields (source, tags, data with changelog, language).
   Used for note, pattern, context, preference, intention and record entries;
   status/alert/suppression/schema entries are never updated through it. Python-side computes the changelog diff before calling this.
   Params: updated, source, tags (jsonb), data (jsonb), language (regconfig), id, owner_id
*/
UPDATE entries SET updated = %s, source = %s, tags = %s::jsonb, data = %s::jsonb, language = %s::regconfig WHERE id = %s AND owner_id = %s
