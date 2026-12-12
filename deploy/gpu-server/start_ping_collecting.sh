#!/bin/bash
# Linux counterpart of deploy/laptop/start_ping_collecting.sh, for the GPU server's own ping
# collection into the central database (improvement 13). Replace this with a
# systemd template unit once it runs all the time (improvement 12.2) -- until
# then, a worker that exits after 60 consecutive timeouts (see
# ingest_ping_stream.py) stays down until this script is rerun.

# Terminate older duplicate ingestion streams to prevent duplicate database writes
pkill -9 -f "deploy/gpu-server/ingest_ping_stream.py"

# Lock onto the project root directory (two levels up from this script)
SCRIPT_DIR=$(dirname "$(readlink -f "$0")")
PROJECT_ROOT=$(dirname "$(dirname "$SCRIPT_DIR")")
cd "$PROJECT_ROOT"

echo "Initializing core database network ingestion channels (GPU server)..."
source .venv/bin/activate

# Designate the target IDs to collect here. Each one needs "&" so it runs in the
# background instead of blocking the next line -- ping never returns on its own.
python3 deploy/gpu-server/ingest_ping_stream.py 4 &

# Scale up targets by adding one line per target ID, each ending in "&":
python3 deploy/gpu-server/ingest_ping_stream.py 239 &
python3 deploy/gpu-server/ingest_ping_stream.py 240 &
python3 deploy/gpu-server/ingest_ping_stream.py 241 &
python3 deploy/gpu-server/ingest_ping_stream.py 242 &
python3 deploy/gpu-server/ingest_ping_stream.py 243 &

echo "[SUCCESS] Telemetry background streams are now actively piping data to PostgreSQL."

# Keep the script in the foreground so Ctrl+C reaches every worker above.
wait
