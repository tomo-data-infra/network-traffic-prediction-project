-- One row per ping, with the minute it belongs to
SELECT
    ts,
    source_id,
    target_id,
    date_trunc('minute', ts) AS minute,
    rtt_ms,                   -- NULL when the ping timed out
    is_timeout
FROM {{ source('ping', 'ping_logs') }}
