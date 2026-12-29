/* name: update_user_profile */
/* mode: literal */
/* Fill in a user's missing email and display name. An email another user has is left out.
   Params: user_id, email, canonical_email, display_name */
WITH new AS (SELECT %s::text AS user_id, %s::text AS email, %s::text AS canonical_email,
                    %s::text AS display_name),
     free AS (SELECT NOT EXISTS (
                  SELECT 1 FROM users u, new
                  WHERE u.canonical_email = new.canonical_email AND u.id <> new.user_id
              ) AS email_is_free)
UPDATE users
SET email = COALESCE(users.email, CASE WHEN email_is_free THEN new.email END),
    canonical_email = COALESCE(
        users.canonical_email, CASE WHEN email_is_free THEN new.canonical_email END),
    display_name = COALESCE(users.display_name, new.display_name),
    updated = now()
FROM new, free
WHERE users.id = new.user_id
  AND ((users.email IS NULL AND new.email IS NOT NULL AND email_is_free)
       OR (users.display_name IS NULL AND new.display_name IS NOT NULL))
