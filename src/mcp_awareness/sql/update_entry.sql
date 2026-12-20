/* name: update_entry */
/* mode: literal */
/* Change the mutable fields of one entry (source, tags, data with changelog, language).
   Used for notes, patterns, context, preferences, intentions and records.
   Status, alert, suppression and schema rows never come through here.
   Python-side computes the changelog diff before calling this.
   Params: updated, source, tags (jsonb), data (jsonb), language (regconfig), id, owner_id
*/
UPDATE entries SET updated = %s, source = %s, tags = %s::jsonb, data = %s::jsonb, language = %s::regconfig WHERE id = %s AND owner_id = %s
