{{ config(
    materialized='incremental',
    unique_key=['source_id', 'target_id', 'hour'],
    incremental_strategy='delete+insert',
    indexes=[
      {'columns': ['source_id', 'target_id', 'hour'], 'unique': True},
      {'columns': ['hour']}
    ]
) }}

SELECT source_id, target_id,
       date_trunc('hour', minute) AS hour,
       sum(n_total)  AS n_total,
       sum(n_ok)     AS n_ok,
       sum(sum_rtt)  AS sum_rtt,
       min(min_rtt)  AS min_rtt,
       max(max_rtt)  AS max_rtt,
       sum(sum_diff) AS sum_diff,
       sum(n_diff)   AS n_diff
FROM {{ ref('ping_rollup_1m') }}
{% if is_incremental() %}
-- Rebuild from one hour before the last hour already in this table
WHERE minute >= (SELECT max(hour) FROM {{ this }}) - interval '1 hour'
{% endif %}
GROUP BY source_id, target_id, date_trunc('hour', minute)
