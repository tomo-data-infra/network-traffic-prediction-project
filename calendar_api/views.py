import json
import time
import jwt
import threading
import requests
import logging
from rest_framework import viewsets
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status
from django.conf import settings
from django.utils import timezone as django_tz
from django.db import connection
from .models import EventSession, PingLog, Target, AIAgentLog
from .serializers import EventSessionSerializer, PingLogSerializer, TargetSerializer
from .utils import predictor, anonymizer, llm_router, semantic_catalog, rag
from .permissions import IsAdminOrReadOnly
from datetime import datetime, timedelta, timezone
import psutil

JST = timezone(timedelta(hours=9))

def _nan_to_none(values):
    """json.dumps emits the invalid literal NaN for float('nan'), which breaks the
    browser's JSON.parse. Swap NaN for None (-> JSON null) before it reaches Response().
    Not called anywhere right now: it was PingDataView's bridge for make_features's
    np.nan output, and _read_rollup_series's SQL NULLs already arrive as Python None
    via psycopg2. Kept for anything that reads from features.make_features directly."""
    return [None if (isinstance(v, float) and v != v) else v for v in values]

# Picks the finest bucket that keeps the chart at roughly <=720 points, per
# "Choosing the display unit": (max window this bucket covers, source table, bucket width).
# ping_rollup_1m/1h are filled by the ping_dbt models (items 21/22) -- see
# calendar_api/models.py's note on source_id for why source_id=1 is hardcoded here
# (single-source today; item 19's multi-source consolidation isn't in scope yet).
_GRANULARITY_LADDER = [
    (timedelta(hours=12), "ping_rollup_1m", "minute", "1 minute"),
    (timedelta(days=2.5), "ping_rollup_1m", "minute", "5 minutes"),
    (timedelta(days=5), "ping_rollup_1m", "minute", "10 minutes"),
    (timedelta(days=7.5), "ping_rollup_1m", "minute", "15 minutes"),
    (timedelta(days=30), "ping_rollup_1h", "hour", "1 hour"),
]
_LONG_RANGE_GRANULARITY = ("ping_rollup_1h", "hour", "1 day")


def _choose_granularity(window_duration):
    for max_duration, table, column, bucket in _GRANULARITY_LADDER:
        if window_duration <= max_duration:
            return table, column, bucket
    return _LONG_RANGE_GRANULARITY


# date_bin with a 1-minute/1-hour width is a no-op on values already truncated to that
# width, so this one query shape covers both the "exact" 1-minute/1-hour cases and the
# coarser 5/10/15-minute and 1-day buckets -- only the table/column/bucket width change.
_ROLLUP_QUERY = """
WITH buckets AS (
    SELECT generate_series(
        date_bin(%(bucket)s::interval, %(start)s::timestamptz, TIMESTAMPTZ '2000-01-01 00:00+09'),
        date_bin(%(bucket)s::interval, %(end)s::timestamptz, TIMESTAMPTZ '2000-01-01 00:00+09')
            - %(bucket)s::interval,
        %(bucket)s::interval
    ) AS bucket
),
agg AS (
    SELECT date_bin(%(bucket)s::interval, {column}, TIMESTAMPTZ '2000-01-01 00:00+09') AS bucket,
           sum(n_total) AS n_total, sum(n_ok) AS n_ok, sum(sum_rtt) AS sum_rtt,
           sum(sum_diff) AS sum_diff, sum(n_diff) AS n_diff
    FROM {table}
    WHERE target_id = %(target_id)s AND source_id = %(source_id)s
      AND {column} >= %(start)s AND {column} < %(end)s
    GROUP BY 1
)
SELECT b.bucket,
       CASE WHEN a.n_ok > 0 THEN a.sum_rtt / a.n_ok END AS mean_rtt,
       CASE WHEN a.n_diff > 0 THEN a.sum_diff / a.n_diff END AS jitter,
       CASE WHEN a.n_total > 0 THEN 1 - a.n_ok::float / a.n_total END AS loss_rate,
       coalesce(a.n_total, 0) AS samples
FROM buckets b
LEFT JOIN agg a ON a.bucket = b.bucket
ORDER BY b.bucket;
"""


def _read_rollup_series(target_id, start, end, source_id=1):
    """Reads one target's series from ping_rollup_1m/1h at whatever granularity keeps
    the chart to ~720 points or fewer. table/column are from the fixed ladder above,
    never request input, so the str.format() here doesn't open a SQL-injection hole --
    only target_id/source_id/start/end/bucket (all real query parameters) go through
    psycopg2's %()s binding."""
    table, column, bucket = _choose_granularity(end - start)
    sql = _ROLLUP_QUERY.format(table=table, column=column)
    with connection.cursor() as cursor:
        cursor.execute(sql, {
            "start": start, "end": end, "bucket": bucket,
            "target_id": target_id, "source_id": source_id,
        })
        rows = cursor.fetchall()

    # bucket (a timestamptz) -> [bucket, mean_rtt, jitter, loss_rate, samples]. A dict
    # keeps insertion order (Python 3.7+), and the tail-fill below only ever overwrites
    # keys already inserted here (it never adds a bucket outside [start, end)), so the
    # chronological order from the query's own ORDER BY survives unchanged.
    bucket_values = {r[0]: list(r) for r in rows}
    if bucket == "1 minute":
        _apply_tail_fill(bucket_values, target_id, source_id, start, end)

    ordered = list(bucket_values.values())
    times = [row[0].isoformat() for row in ordered]
    mean_rtt = [row[1] for row in ordered]
    jitter = [row[2] for row in ordered]
    loss_rate = [row[3] for row in ordered]
    samples = [row[4] for row in ordered]
    return times, mean_rtt, jitter, loss_rate, samples


# Mirrors ping_rollup_1m.sql's own two-step shape (a windowed per-row diff, then a
# grouped sum/count) -- a window function can't sit directly inside an aggregate in the
# same SELECT, so the per-row jitter diff has to be computed in its own CTE first.
_TAIL_QUERY = """
WITH s AS (
    SELECT date_trunc('minute', ts) AS minute, rtt_ms,
           abs(rtt_ms - lag(rtt_ms) OVER (
               PARTITION BY date_trunc('minute', ts), (rtt_ms IS NULL)
               ORDER BY ts)) AS diff
    FROM ping_logs
    WHERE target_id = %(target_id)s AND source_id = %(source_id)s
      AND ts >= %(tail_start)s AND ts < %(end)s
)
SELECT minute,
       count(*)      AS n_total,
       count(rtt_ms) AS n_ok,
       sum(rtt_ms)   AS sum_rtt,
       sum(diff)     AS sum_diff,
       count(diff)   AS n_diff
FROM s
GROUP BY minute;
"""


def _apply_tail_fill(bucket_values, target_id, source_id, start, end):
    """ping_rollup_1m only holds finished minutes up through whenever the Dagster
    sensor last ran (item 22) -- normally a minute or two behind "now", potentially
    much more if dbt/Dagster has stalled. Re-aggregate whatever that gap left out
    straight from ping_logs (idx_pinglog_target_ts makes this a cheap per-target range
    scan) and overwrite those buckets in place, so the default Real Time Monitor view
    doesn't sit truncated at the right edge waiting for the next scheduled run."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT max(minute) FROM ping_rollup_1m WHERE target_id = %s AND source_id = %s",
            [target_id, source_id],
        )
        (last_aggregated,) = cursor.fetchone()

    # No rollup row at all yet for this target (brand new target, or Dagster hasn't
    # built anything for it) -- fall back to aggregating the whole requested window.
    tail_start = last_aggregated if last_aggregated is not None else start
    if tail_start >= end:
        return

    with connection.cursor() as cursor:
        cursor.execute(_TAIL_QUERY, {
            "target_id": target_id, "source_id": source_id,
            "tail_start": tail_start, "end": end,
        })
        tail_rows = cursor.fetchall()

    for minute, n_total, n_ok, sum_rtt, sum_diff, n_diff in tail_rows:
        if minute not in bucket_values:
            continue  # outside [start, end)'s bucket series -- shouldn't happen, skip defensively
        mean_rtt = sum_rtt / n_ok if n_ok else None
        jitter = sum_diff / n_diff if n_diff else None
        loss_rate = (1 - n_ok / n_total) if n_total else None
        bucket_values[minute] = [minute, mean_rtt, jitter, loss_rate, n_total]

logger = logging.getLogger("netops_agent")
if not logger.handlers:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("[%(asctime)s] %(levelname)s %(message)s"))
    logger.addHandler(handler)
logger.setLevel(logging.INFO)

class EventSessionViewSet(viewsets.ModelViewSet):
    """API endpoint that allows event_sessions to be viewed or edited."""
    queryset = EventSession.objects.all()
    serializer_class = EventSessionSerializer
    permission_classes = [IsAdminOrReadOnly]


class AdminLoginView(APIView):
    """Issues a short-lived JWT after checking the admin password server-side."""
    def post(self, request):
        password = request.data.get("password", "")
        if not settings.ADMIN_PASSWORD or password != settings.ADMIN_PASSWORD:
            return Response({"error": "Incorrect password"}, status=status.HTTP_401_UNAUTHORIZED)

        token = jwt.encode(
            {"role": "admin", "exp": int(time.time()) + 8 * 3600},
            settings.SECRET_KEY,
            algorithm="HS256",
        )
        return Response({"token": token})

class PingLogViewSet(viewsets.ModelViewSet):
    """Raw ping_logs view, limited to the latest 100 rows."""
    queryset = PingLog.objects.all()
    serializer_class = PingLogSerializer
    permission_classes = [IsAdminOrReadOnly]

    def get_queryset(self):
        return PingLog.objects.all().order_by('-ts')[:100]

class TargetViewSet(viewsets.ModelViewSet):
    queryset = Target.objects.all()
    serializer_class = TargetSerializer
    permission_classes = [IsAdminOrReadOnly]

class TrainModelView(APIView):
    """Endpoint to trigger baseline calculation manually from the UI dashboard."""
    permission_classes = [IsAdminOrReadOnly]

    def post(self, request):
        try:
            profiles = predictor.train_baseline_profiles(days_back=30)
            return Response({"status": "Model successfully retrained", "profiles": profiles})
        except Exception as e:
            return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

class PingDataView(APIView):
    """
    Returns aggregated telemetry, a statistical forecast, and overlapping calendar events for a time window.
    Intentionally unauthenticated (read-only, GET-only) so the public dashboard demo works without a login.
    """
    MAX_TARGETS = 4

    def get(self, request):
        start_str = request.query_params.get("start")
        end_str = request.query_params.get("end")

        # Default to the latest 30 minutes (JST) if no window is given
        now = datetime.now(JST).replace(second=0, microsecond=0)
        try:
            start = datetime.fromisoformat(start_str).replace(tzinfo=JST) if start_str else now - timedelta(minutes=30)
            end = datetime.fromisoformat(end_str).replace(tzinfo=JST) if end_str else now
        except ValueError:
            return Response(
                {"error": "Invalid date format configuration. Please pass clean ISO 8601 strings."},
                status=status.HTTP_400_BAD_REQUEST
            )

        if start >= end:
            return Response(
                {"error": "Chronological conflict: Start window parameter cannot occur after or equal to the end window."},
                status=status.HTTP_400_BAD_REQUEST
            )

        # No more 12-hour cap: longer ranges now read from the ping_rollup_1m/1h tables
        # (items 21/22) at a coarser bucket size instead of re-aggregating raw per-second
        # rows in Python, so the response stays cheap regardless of range length.
        raw_target_ids = request.query_params.get("target_ids", "1")
        requested_ids = [int(x) for x in raw_target_ids.split(',') if x.strip().isdigit()][:self.MAX_TARGETS]
        valid_ids = set(Target.objects.filter(id__in=requested_ids).values_list('id', flat=True))
        target_ids = [tid for tid in requested_ids if tid in valid_ids] or [1]

        agg_times = []
        series = {}
        for tid in target_ids:
            times, mean_rtt, jitter, loss_rate, samples = _read_rollup_series(
                target_id=tid, start=start, end=end
            )
            if not agg_times:
                agg_times = times
            series[str(tid)] = {
                "mean_rtt": mean_rtt, "jitter": jitter, "loss_rate": loss_rate, "samples": samples
            }

        # Forecasting work is on hold (see predictor.py) -- only the first requested
        # target gets a forecast line for now.
        forecast_data = predictor.forecast_remaining_day(start, end, target_id=target_ids[0])

        overlapping_events = EventSession.objects.filter(start_ts__lt=end, end_ts__gt=start).order_by('start_ts')
        events_payload = [{
            "id": evt.session_id,
            "title": evt.event_name,
            "start": evt.start_ts.isoformat(),
            "end": evt.end_ts.isoformat(),
            "category": evt.session_category,
            "devices": evt.expected_devices
        } for evt in overlapping_events]

        return Response({
            "times": agg_times,
            "series": series,
            "forecast": forecast_data,
            "events": events_payload
        })

def run_database_maintenance():
    """Refreshes materialized views on a background thread. Read-only against raw ping_logs."""
    now = django_tz.now()
    logger.info(
        "[Background DB Task] Maintenance initialized at %s JST",
        now.astimezone(JST).strftime("%Y-%m-%d %H:%M:%S")
    )

    try:
        with connection.cursor() as cursor:
            logger.info("[Background DB Task] Refreshing minute_rollups...")
            cursor.execute("REFRESH MATERIALIZED VIEW CONCURRENTLY minute_rollups;")

            logger.info("[Background DB Task] Refreshing hourly_rollups...")
            cursor.execute("REFRESH MATERIALIZED VIEW CONCURRENTLY hourly_rollups;")

            logger.info("[Background DB Task] Refreshing daily_rollups...")
            cursor.execute("REFRESH MATERIALIZED VIEW CONCURRENTLY daily_rollups;")

            logger.info("[Background DB Task] Analyzing ping_logs for planner statistics...")
            cursor.execute("ANALYZE ping_logs;")

        logger.info("[Background DB Task] Database optimization cycle completed successfully.")
    except Exception:
        logger.exception("[Background DB Task] Materialized view refresh failure")

class DatabaseMaintenanceView(APIView):
    """API endpoint to trigger view updates from the frontend dashboard."""
    permission_classes = [IsAdminOrReadOnly]

    def post(self, request, *args, **kwargs):
        try:
            maintenance_thread = threading.Thread(target=run_database_maintenance)
            maintenance_thread.daemon = True
            maintenance_thread.start()
            
            return Response({
                "status": "success",
                "message": "Database optimization sequence started in the background."
            }, status=status.HTTP_202_ACCEPTED)
        except Exception as e:
            return Response({
                "status": "error",
                "message": f"Failed to initialize background task: {str(e)}"
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

class NetOpsAgentCoreView(APIView):
    """
    Text-to-JSON-to-SQL NetOps agent: translates a natural-language question into
    a Cube.js query, executes it, and synthesizes a natural-language answer.

    Intentionally unauthenticated: this is a public chat demo, and every query is
    structurally read-only (see llm_router/anonymizer) and fully audited via AIAgentLog.
    """

    def post(self, request):
        try:
            start_time = time.time()

            user_question = request.data.get("question", "").strip()
            if not user_question:
                return Response({"error": "No question provided"}, status=status.HTTP_400_BAD_REQUEST)

            safe_masked_question, ip_token_map = self._mask_question(user_question)
            system_prompt = self._build_system_prompt(safe_masked_question)

            cube_query_raw, llm_elapsed_ms = self._run_llm_cascade(system_prompt, safe_masked_question)
            self._log_llm_payload(cube_query_raw, llm_elapsed_ms)

            cube_query, early_response = self._parse_and_validate_llm_query(cube_query_raw)
            if early_response is not None:
                return early_response

            try:
                final_cube_payload = anonymizer.resolve_tokens_to_db_filters(cube_query, ip_token_map)
            except Exception as anon_err:
                return Response({
                    "error": f"Anonymizer resolution mapping failure: {str(anon_err)}"
                }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

            # Force JST regardless of what (if anything) the LLM set -- this app's dateRange
            # semantics ("September 10") and displayed timestamps should match its one true
            # operating timezone (config/settings.py TIME_ZONE), not Cube.js's UTC default.
            final_cube_payload["timezone"] = "Asia/Tokyo"

            cube_res, body, analytics_data = self._dispatch_cube_query(final_cube_payload)

            if cube_res is None or getattr(cube_res, "status_code", None) != 200:
                err_msg = cube_res.text if cube_res else "Connection Timeout / Unreachable"
                logger.warning("Cube fallback triggered | %s", err_msg)
                fallback_answer_text = llm_router.query_tier3_local_ollama(system_prompt, safe_masked_question)
                return Response({"answer": fallback_answer_text}, status=status.HTTP_200_OK)

            self._log_cube_result(body, analytics_data)

            final_text = self._synthesize_answer(user_question, analytics_data)

            execution_time = time.time() - start_time
            self._log_completion(execution_time)
            self._log_interaction(user_question, final_cube_payload, analytics_data, final_text, execution_time)

            return Response({
                "answer": final_text,
                "executed_cube_payload": final_cube_payload,
                "execution_seconds": round(execution_time, 3)
            }, status=status.HTTP_200_OK)

        except Exception as e:
            logger.exception("Critical backend crash")
            return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    # ---- Stage 1: input sanitization -------------------------------------------------

    def _mask_question(self, user_question):
        """Mask IPs before anything leaves the process (LLM calls, logs)."""
        return anonymizer.mask_sensitive_data(user_question)

    def _build_system_prompt(self, question):
        # RAG: embed the question, retrieve only the catalog entries relevant to it (falls
        # back to the full catalog on any embedding failure), inject as business vocabulary.
        relevant_entries = rag.retrieve_relevant_catalog_entries(question)
        business_terms = semantic_catalog.build_catalog_context(relevant_entries)

        # Known node aliases, injected as a controlled vocabulary (not a RAG similarity
        # search -- an alias like "R1_DGW" is an exact identifier, not a paraphrase-prone
        # business term, so a plain lookup list is the right mechanism here).
        known_labels = list(
            Target.objects.exclude(label__isnull=True).exclude(label="").values_list("label", flat=True)
        )
        labels_hint = ", ".join(known_labels) if known_labels else "(none configured)"

        return f"""
            You are an AI NetOps Data Agent. Your task is to translate network queries into a Cube.js semantic layer query JSON object.

            AVAILABLE MODEL TARGETS:
            Measures:
            - "PingLogs.highestRtt": Absolute worst 1-second instantaneous latency spike.
            - "PingLogs.meanRtt": 1-minute baseline average latency.
            - "PingLogs.packetLossRate": Percentage of packet drops.

            Dimensions:
            - "PingLogs.ts": The timestamp of network log events.
            - "Targets.ip": The target IP address string variable. Only use this if the user's
              question itself contains a literal IP-like token (e.g. "TARGET_NODE_1").
            - "Targets.label": A human-readable alias for a target node (e.g. "R1_DGW"). Prefer
              this over "Targets.ip" whenever the user refers to a node by name.

            KNOWN TARGET NODE ALIASES: {labels_hint}

            BUSINESS TERMINOLOGY (map these phrases to the technical measures above):
            {business_terms}

            FILTER COMPLIANCE REQ:
            - If the user's question names a specific node (by alias or IP), you MUST add exactly
              ONE filter: "Targets.label" equal to the matching alias from KNOWN TARGET NODE
              ALIASES (preferred), or "Targets.ip" only if the user gave a literal IP-like token.
              Never include both.
            - If the user's question does NOT name a specific node, do NOT include any
              "Targets.*" filter at all.

            OUTPUT METRIC TEMPLATE EXAMPLE:
            {{
            "measures": ["PingLogs.highestRtt"],
            "timeDimensions": [{{
                "dimension": "PingLogs.ts",
                "dateRange": ["2026-06-19", "2026-06-19"],
                "granularity": "minute"
            }}],
            "filters": [{{
                "member": "Targets.ip",
                "operator": "equals",
                "values": ["TARGET_NODE_1"]
            }}],
            "order": {{"PingLogs.highestRtt": "desc"}},
            "limit": 1
            }}
            (If the node was named by alias rather than IP, use "member": "Targets.label" in the
            filter above instead of "Targets.ip" -- everything else stays the same. "TARGET_NODE_1"
            above is just a placeholder; substitute whichever alias or IP-token the question named.)
            Assume current year is 2026 if omitted. Return raw JSON block object only.
            """

    # ---- Stage 2: LLM cascade ---------------------------------------------------------

    def _run_llm_cascade(self, system_prompt, masked_question):
        llm_start = time.perf_counter()
        cube_query_raw = llm_router.cascade_llm_router(system_prompt, masked_question)
        llm_elapsed_ms = (time.perf_counter() - llm_start) * 1000
        return cube_query_raw, llm_elapsed_ms

    def _log_llm_payload(self, cube_query_raw, llm_elapsed_ms):
        try:
            logger.info(
                "LLM payload | elapsed_ms=%.1f | status=%s", llm_elapsed_ms,
                json.dumps(cube_query_raw, ensure_ascii=False, indent=2)[:1000]
            )
        except TypeError:
            logger.info("LLM payload | elapsed_ms=%.1f | status=%s", llm_elapsed_ms, str(cube_query_raw)[:1000])

    def _parse_and_validate_llm_query(self, cube_query_raw):
        """Returns (parsed_query, None) on success, or (None, early_response) to short-circuit the request."""
        if isinstance(cube_query_raw, dict) and "error" in cube_query_raw:
            return None, Response({"answer": "I don't know."}, status=status.HTTP_200_OK)

        if isinstance(cube_query_raw, str):
            try:
                cube_query_raw = json.loads(cube_query_raw.strip())
            except Exception:
                return None, Response({"answer": "Malformed AI response structure received."}, status=status.HTTP_200_OK)

        if not isinstance(cube_query_raw, dict) or "measures" not in cube_query_raw:
            return None, Response({
                "answer": "Could not map query schema details accurately. Please verify your parameter constraints.",
                "executed_cube_payload": {}
            }, status=status.HTTP_200_OK)

        return cube_query_raw, None

    # ---- Stage 3: Cube.js dispatch -----------------------------------------------------

    def _dispatch_cube_query(self, final_cube_payload):
        cube_secret = settings.CUBE_API_SECRET
        token_payload = {"exp": int(time.time()) + 3600}
        auth_token = jwt.encode(token_payload, cube_secret, algorithm="HS256")

        cube_api_endpoint = llm_router.ensure_endpoint_suffix(settings.CUBE_API_URL, '/cubejs-api/v1/load')

        logger.info("Cube request start | url=%s | payload_keys=%s", cube_api_endpoint, list(final_cube_payload.keys()))

        cube_res = None
        body = {}
        analytics_data = []

        cube_start = time.perf_counter()
        try:
            cube_res = requests.post(
                cube_api_endpoint,
                json={"query": final_cube_payload},
                headers={"Authorization": auth_token, "Content-Type": "application/json"},
                timeout=15.0
            )
            cube_elapsed_ms = (time.perf_counter() - cube_start) * 1000
            logger.info("Cube request done | elapsed_ms=%.1f | status=%s", cube_elapsed_ms, cube_res.status_code)

            body = cube_res.json()
            analytics_data = body.get("data", [])
        except requests.RequestException:
            logger.exception("Cube request failed")
        except ValueError as e:
            logger.error("Cube returned invalid JSON | %s", e)

        return cube_res, body, analytics_data

    def _log_cube_result(self, body, analytics_data):
        if body.get("error"):
            logger.warning("Cube application error | %s", body.get("error"))
        elif not analytics_data:
            logger.warning("Cube returned no data | body=%s", body)
        else:
            logger.info("Cube success | rows=%d | slowQuery=%s", len(analytics_data), body.get("slowQuery", False))

    # ---- Stage 4: answer synthesis ------------------------------------------------------

    def _synthesize_answer(self, user_question, analytics_data):
        # Relabel raw Cube.js measure keys (e.g. "PingLogs.meanRtt") with friendly display
        # names/units, and reformat PingLogs.ts into "YYYY-MM-DD HH:MM (JST)" -- both for the
        # synthesis prompt only. The caller still logs analytics_data unchanged (see
        # _log_interaction) since raw member names/timestamps are more useful in logs. JST
        # formatting is done here in Python, not left to the small local Ollama model, since
        # timezone arithmetic is exactly the kind of thing a 1.5b model gets wrong silently.
        display_data = semantic_catalog.relabel_rows(analytics_data)
        display_data = semantic_catalog.format_timestamps(display_data)
        synthesis_prompt = f"Synthesize this database data context into a concise message answer responding to: '{user_question}'. Data: {json.dumps(display_data)}"

        ollama_endpoint = llm_router.ensure_endpoint_suffix(settings.OLLAMA_API_URL, '/api/generate')

        payload = {
            "model": "qwen2.5:1.5b",
            "prompt": synthesis_prompt,
            "stream": False,
            "options": {
                "temperature": 0.3,
            }
        }

        ollama_start = time.perf_counter()
        try:
            synthesis_res = requests.post(ollama_endpoint, json=payload, timeout=60.0)
            ollama_elapsed_ms = (time.perf_counter() - ollama_start) * 1000
            if synthesis_res.status_code == 200:
                final_text = synthesis_res.json().get('response', '').strip()
            else:
                final_text = f"Data retrieved successfully, but local synthesis node returned status {synthesis_res.status_code}."
            logger.info("Ollama synthesis done | elapsed_ms=%.1f | status=%s", ollama_elapsed_ms, synthesis_res.status_code)
        except Exception as ollama_err:
            # Ollama being slow/offline shouldn't turn into a 500 for the user
            final_text = f"Data retrieved successfully. (Local synthesis layer offline: {str(ollama_err)})"

        return final_text

    # ---- Stage 5: diagnostics & audit trail ---------------------------------------------

    def _log_completion(self, execution_time):
        rss_mb = psutil.Process().memory_info().rss / (1024 * 1024)
        logger.info("Request completed | total_elapsed_s=%.3f | rss_mb=%.1f", execution_time, rss_mb)

    def _log_interaction(self, user_question, final_cube_payload, analytics_data, final_text, execution_time):
        try:
            AIAgentLog.objects.create(
                user_prompt=user_question,
                generated_sql=json.dumps(final_cube_payload, ensure_ascii=False),
                db_output=json.dumps(analytics_data, ensure_ascii=False)[:10000],
                final_response=final_text,
                latency_seconds=execution_time,
            )
        except Exception:
            logger.exception("Failed to write ai_agent_logs entry")
