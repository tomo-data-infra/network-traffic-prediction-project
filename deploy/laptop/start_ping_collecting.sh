#!/bin/bash
# Terminate older duplicate ingestion streams to prevent duplicate database writes
pkill -9 -f "ingest_ping_stream.py"

# Lock onto the project root directory (two levels up from this script)
SCRIPT_DIR=$(dirname "$(readlink -f "$0")")
PROJECT_ROOT=$(dirname "$(dirname "$SCRIPT_DIR")")
cd "$PROJECT_ROOT"

echo "Initializing core database network ingestion channels..."
source .venv/bin/activate

# Designate the target IDs to collect here. Each one needs "&" so it runs in the
# background instead of blocking the next line -- ping -t never returns on its own.
python scripts/ingest_ping_stream.py 4 &

# Scale up targets by adding one line per target ID, each ending in "&":
python scripts/ingest_ping_stream.py 239 &

echo "[SUCCESS] Telemetry background streams are now actively piping data to PostgreSQL."

# Keep the script in the foreground so Ctrl+C reaches every worker above.
# Without this, the script would exit immediately and leave the workers
# running detached, with no single command to stop them all together.
wait
