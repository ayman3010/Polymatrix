#!/bin/bash
set -e

PORT="${PORT:-5000}"
echo "Starting application on port $PORT..."
exec uv run gunicorn \
    --bind "0.0.0.0:$PORT" \
    --worker-class gthread \
    --workers 2 \
    --threads 4 \
    --timeout 120 \
    --chdir server \
    app:app
