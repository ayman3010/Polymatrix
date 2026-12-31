#!/bin/bash
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "Starting Flask backend..."
cd "$SCRIPT_DIR/server"
python3 app.py &
FLASK_PID=$!

echo "Waiting for Flask on http://127.0.0.1:5001 ..."
for i in $(seq 1 120); do
  if ! kill -0 "$FLASK_PID" 2>/dev/null; then
    echo "Flask exited before becoming ready." >&2
    exit 1
  fi
  if python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:5001/health', timeout=1)" >/dev/null 2>&1; then
    echo "Flask is ready."
    break
  fi
  if [ "$i" -eq 120 ]; then
    echo "Timed out waiting for Flask on port 5001." >&2
    exit 1
  fi
  sleep 0.25
done

echo "Starting Vite frontend..."
cd "$SCRIPT_DIR"
npm run dev
