{{ config(
    materialized='incremental',
    unique_key=['source_id', 'target_id', 'minute'],
    incremental_strategy='delete+insert',
    indexes=[
      {'columns': ['source_id', 'target_id', 'minute'], 'unique': True},
      {'columns': ['minute']}
    ]
) }}

WITH s AS (
    SELECT source_id, target_id, minute, rtt_ms,
           abs(rtt_ms - lag(rtt_ms) OVER (
               PARTITION BY source_id, target_id, minute, (rtt_ms IS NULL)
               ORDER BY ts)) AS diff
    FROM {{ ref('stg_ping_logs') }}
    -- Filter on ts, not minute, so the index on ping_logs.ts can be used
    WHERE ts < date_trunc('minute', now())            -- skip the minute still in progress
    {% if is_incremental() %}
      -- Rebuild the last 10 minutes already in the table, plus anything newer
      AND ts >= (SELECT max(minute) FROM {{ this }}) - interval '10 minutes'
    {% endif %}
)
SELECT source_id, target_id, minute,
       count(*)     AS n_total,
       count(rtt_ms) AS n_ok,
       sum(rtt_ms)  AS sum_rtt,
       min(rtt_ms)  AS min_rtt,
       max(rtt_ms)  AS max_rtt,
       sum(diff)    AS sum_diff,
       count(diff)  AS n_diff
FROM s
GROUP BY source_id, target_id, minute
