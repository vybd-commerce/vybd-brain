#!/bin/sh
# Railway start: apply both migration histories, then serve the API.
set -e
alembic -c packages/brain/alembic.ini upgrade head
alembic -c packages/server/alembic.ini upgrade head
exec uvicorn server.main:app --host 0.0.0.0 --port "${PORT:-8000}"
