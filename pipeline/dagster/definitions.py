"""Runs the ping_dbt rollup models only when there are new, not-yet-aggregated rows.

Connection comes from the same five DB_* environment variables the rest of this project
uses (see ../../.env.example). The real .env lives one level above the repo root -- export
it into this process before `dagster dev`. Run from this directory (pipeline/dagster/) so
`dagster dev` picks up ./dagster.yaml (only read from the working directory when
DAGSTER_HOME is unset):
`set -a; source ../../../.env; set +a; dagster dev -f definitions.py`.
"""
import os
from pathlib import Path

import psycopg2
from dagster import (AssetExecutionContext, AssetSelection, DefaultSensorStatus, Definitions,
                      RunRequest, SensorEvaluationContext, SkipReason, define_asset_job, sensor)
from dagster_dbt import DbtCliResource, DbtProject, dbt_assets

dbt_project = DbtProject(project_dir=Path(__file__).parent.parent / "dbt")
# dbt_project.prepare_if_dev()


def _get_connection():
    return psycopg2.connect(
        host=os.environ["DB_HOST"],
        port=os.environ["DB_PORT"],
        dbname=os.environ["DB_NAME"],
        user=os.environ["DB_USER"],
        password=os.environ["DB_PASSWORD"],
    )


# Every dbt model and test becomes a Dagster asset
@dbt_assets(manifest=dbt_project.manifest_path)
def ping_dbt_assets(context: AssetExecutionContext, dbt: DbtCliResource):
    yield from dbt.cli(["build"], context=context).stream()


rollup_job = define_asset_job("rollup_job", selection=AssetSelection.all())


@sensor(job=rollup_job, minimum_interval_seconds=60, default_status=DefaultSensorStatus.RUNNING)
def new_ping_rows_sensor(context: SensorEvaluationContext):
    # The cursor is the minute up to which rows have already been aggregated
    since = context.cursor or "1970-01-01T00:00:00+00:00"
    conn = _get_connection()
    try:
        with conn.cursor() as cur:
            # Is there any row in a finished minute that hasn't been aggregated yet?
            cur.execute("""
                SELECT date_trunc('minute', now()),
                       EXISTS (SELECT 1 FROM ping_logs
                               WHERE ts >= %s AND ts < date_trunc('minute', now()))
            """, (since,))
            current_minute, has_new = cur.fetchone()
    finally:
        conn.close()
    if not has_new:
        return SkipReason(f"No new rows since {since}")
    context.update_cursor(current_minute.isoformat())
    return RunRequest(run_key=current_minute.isoformat())


defs = Definitions(
    assets=[ping_dbt_assets],
    jobs=[rollup_job],
    sensors=[new_ping_rows_sensor],
    resources={"dbt": DbtCliResource(project_dir=dbt_project)},
)
