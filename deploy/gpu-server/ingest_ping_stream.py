#!/usr/bin/env python3
"""Linux ping ingestion worker for the GPU server's central database.

Counterpart of scripts/ingest_ping_stream.py (which stays WSL2/Windows-only and
untouched). Reads Linux `ping -D -O` output instead of ping.exe's Japanese text,
writes straight into the central `ping_logs` (where `source_id` has no default
and `targets` has no `ip` column -- only `address`), and includes the reconnect/
resend/CPU-spin fixes from improvement 16 that improvement 13 folds in.
"""

import os
import sys
import subprocess
import re
import threading
import time
from datetime import datetime, timezone
import psycopg2
from dotenv import load_dotenv

# Resolve paths dynamically relative to the script location (two levels under
# the repo root: deploy/gpu-server/ingest_ping_stream.py)
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(os.path.dirname(SCRIPT_DIR))
load_dotenv(os.path.join(PROJECT_ROOT, "../.env"))

# Validate CLI arguments
if len(sys.argv) < 2:
    print("[ERROR] Target ID argument missing.")
    print("Usage: python3 deploy/gpu-server/ingest_ping_stream.py <TARGET_ID>")
    sys.exit(1)

try:
    TARGET_ID = int(sys.argv[1])
except ValueError:
    print("[ERROR] Target ID must be an integer.")
    sys.exit(1)

# ---- Database Initialization & Infrastructure Check ----
try:
    db_name = os.getenv("DB_NAME")
    db_user = os.getenv("DB_USER")
    db_password = os.getenv("DB_PASSWORD")
    db_host = os.getenv("DB_HOST")
    db_port = os.getenv("DB_PORT")
    source_id_raw = os.getenv("SOURCE_ID")

    missing_vars = [var_name for var_name, val in [
        ("DB_NAME", db_name), ("DB_USER", db_user), ("DB_HOST", db_host),
        ("DB_PORT", db_port), ("SOURCE_ID", source_id_raw),
    ] if not val]

    if missing_vars:
        print(f"[FATAL CONFIG ERROR] Missing required environment variables: {', '.join(missing_vars)}")
        print("Please check that your root '.env' file exists and is configured correctly.")
        sys.exit(1)

    try:
        SOURCE_ID = int(source_id_raw)
    except ValueError:
        print(f"[FATAL CONFIG ERROR] SOURCE_ID must be an integer, got: {source_id_raw!r}")
        sys.exit(1)

    DB_PARAMS = dict(dbname=db_name, user=db_user, password=db_password, host=db_host, port=db_port)

    conn = psycopg2.connect(**DB_PARAMS)
    cur = conn.cursor()

    # Fail fast on a bad SOURCE_ID rather than let every insert fail silently later
    cur.execute("SELECT label FROM sources WHERE id = %s;", (SOURCE_ID,))
    if not cur.fetchone():
        print(f"[FATAL] SOURCE_ID {SOURCE_ID} does not exist in the sources table.")
        sys.exit(1)

    # The central targets table has no `ip` column -- only `address`, the value
    # that gets passed straight to `ping`.
    cur.execute("SELECT address FROM targets WHERE id = %s;", (TARGET_ID,))
    result = cur.fetchone()
    if not result:
        print(f"[FATAL] Target ID {TARGET_ID} does not exist in inventory database.")
        sys.exit(1)

    TARGET_ADDRESS = result[0]
except Exception as e:
    print(f"[FATAL DB CRASH] Connection or Lookup failed: {e}")
    sys.exit(1)

# ---- Logging & Regex Compilation ----
LOG_DIR = os.path.join(PROJECT_ROOT, "logs")
os.makedirs(LOG_DIR, exist_ok=True)
TIMESTAMP_STR = datetime.now().strftime("%Y%m%d_%H%M%S")
LOGFILE = os.path.join(LOG_DIR, f"ping_target_id_{TARGET_ID}_{TIMESTAMP_STR}.log")

# Linux `ping -4 -D -O -n -s 32`: -D stamps a UNIX epoch on every line itself, so
# unlike the Windows script this file never needs to prepend its own wall clock.
# Reply:  [epoch] N bytes from IP: icmp_seq=N ttl=N time=N.N ms
# Lost:   [epoch] no answer yet for icmp_seq=N   (printed because of -O)
re_reply = re.compile(
    r"^\[(?P<epoch>\d+\.\d+)\] \d+ bytes from (?P<ip>[\d.]+): "
    r"icmp_seq=(?P<seq>\d+) ttl=(?P<ttl>\d+) time=(?P<rtt>[\d.]+) ms"
)
re_lost = re.compile(r"^\[(?P<epoch>\d+\.\d+)\] no answer yet for icmp_seq=(?P<seq>\d+)")

INSERT_SQL = """
INSERT INTO ping_logs (ts, target_id, seq, rtt_ms, is_timeout, source_id)
VALUES (%s, %s, %s, %s, %s, %s)
ON CONFLICT DO NOTHING;
"""

# One lock guards buf_rows AND every use of cur/conn, so the main thread's
# real-time inserts and the background retry thread never touch the shared
# cursor at the same time.
db_lock = threading.Lock()
buf_rows = []


def epoch_to_ts(epoch_str):
    return datetime.fromtimestamp(float(epoch_str), tz=timezone.utc)


def reconnect():
    """Re-open the DB connection after a drop. Caller must hold db_lock."""
    global conn, cur
    try:
        conn.close()
    except Exception:
        pass
    conn = psycopg2.connect(**DB_PARAMS)
    cur = conn.cursor()
    print("[DB RECOVERY] Reconnected to the database.")


def insert_row(ts, is_timeout, seq, rtt=None):
    row = (ts, TARGET_ID, seq, rtt, is_timeout, SOURCE_ID)
    with db_lock:
        try:
            cur.execute(INSERT_SQL, row)
            conn.commit()
            return
        except Exception as e:
            print(f"[DB ERROR] Real-time insert failed: {e}. Buffering row.")
            try:
                conn.rollback()
            except Exception:
                pass
            try:
                reconnect()
            except Exception as reconnect_err:
                print(f"[DB ERROR] Reconnect attempt failed: {reconnect_err}")
            buf_rows.append(row)


def batch_commit_thread():
    """Retries buffered rows every 60s. Only rows that actually commit are
    removed from buf_rows -- a row that fails again stays queued for the next
    pass instead of being silently dropped."""
    while True:
        time.sleep(60)
        with db_lock:
            if not buf_rows:
                continue
            still_pending = []
            for row in buf_rows:
                try:
                    cur.execute(INSERT_SQL, row)
                except Exception as e:
                    print(f"[DB ERROR] Buffered retry failed, keeping row for next pass: {e}")
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                    try:
                        reconnect()
                    except Exception as reconnect_err:
                        print(f"[DB ERROR] Reconnect attempt failed: {reconnect_err}")
                    still_pending.append(row)
                else:
                    conn.commit()
            buf_rows[:] = still_pending


threading.Thread(target=batch_commit_thread, daemon=True).start()


def start_ping():
    env = dict(os.environ, LC_ALL="C")
    return subprocess.Popen(
        ["ping", "-4", "-D", "-O", "-n", "-s", "32", TARGET_ADDRESS],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        env=env,
    )


print(f"[*] Starting background ingestion process for Target ID: {TARGET_ID} ({TARGET_ADDRESS}), Source ID: {SOURCE_ID}")
print(f"[*] Local log file mirror path: {LOGFILE}")

CONSECUTIVE_TIMEOUT_LIMIT = 60
consecutive_timeouts = 0
proc = start_ping()

try:
    while True:
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue

            with open(LOGFILE, "a", encoding="utf-8") as f:
                f.write(line + "\n")

            m = re_reply.match(line)
            if m:
                consecutive_timeouts = 0
                ts = epoch_to_ts(m["epoch"])
                rtt = float(m["rtt"])
                seq = int(m["seq"])
                insert_row(ts, False, seq, rtt=rtt)
                continue

            m = re_lost.match(line)
            if m:
                consecutive_timeouts += 1
                ts = epoch_to_ts(m["epoch"])
                seq = int(m["seq"])
                insert_row(ts, True, seq)
                if consecutive_timeouts >= CONSECUTIVE_TIMEOUT_LIMIT:
                    print(
                        f"[FATAL] {consecutive_timeouts} consecutive timeouts; exiting so a "
                        f"process supervisor (systemd Restart=always, improvement 12.2) "
                        f"restarts this worker and re-resolves the hostname."
                    )
                    proc.terminate()
                    sys.exit(1)
                continue

        # The for-loop above only returns when proc.stdout hits EOF, i.e. ping itself
        # exited (crashed, network down, killed). Without this check, looping straight
        # back to `while True` would spin at full CPU forever instead of waiting.
        exit_code = proc.poll()
        print(f"[PROCESS RUNTIME ERROR] ping exited unexpectedly (code {exit_code}). Restarting in 5s.")
        time.sleep(5)
        proc = start_ping()

except KeyboardInterrupt:
    print("Stopping ping ingestion...")

finally:
    proc.terminate()
    with db_lock:
        cur.close()
        conn.close()
