#!/bin/sh
set -e

# Run Alembic migrations and seed demo data
echo "Running database migrations..."
mcp-awareness-migrate
# The server works without the demo data, so a problem there doesn't stop it.
python /app/seed_demo.py || echo "Couldn't add the demo data (see above). Starting without it."

# Start the server
exec mcp-awareness
