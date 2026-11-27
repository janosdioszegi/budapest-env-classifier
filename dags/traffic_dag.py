from airflow import DAG
from airflow.providers.standard.operators.bash import BashOperator
from airflow.models import Variable
from datetime import timedelta
import os

import pendulum

PROJECT_ROOT = Variable.get("PROJECT_ROOT")
PYTHON = os.getenv("PYTHON_PATH", "python")
SCRIPTS = f"{PROJECT_ROOT}/scripts"

default_args = {
    "retries": 1,
    "retry_delay": timedelta(minutes=2),
}


with DAG(
    dag_id="traffic_etl_pipeline",
    default_args=default_args,
    start_date=pendulum.datetime(2025, 1, 1, tz="Europe/Budapest"),
    schedule="*/30 * * * *",
    catchup=False,
    max_active_runs=1,
) as etl_dag:

    extract = BashOperator(
        task_id="extract",
        bash_command=f"{PYTHON} {SCRIPTS}/extract.py {PROJECT_ROOT}",
    )

    transform_load = BashOperator(
        task_id="transform_load",
        bash_command=(
            f"{PYTHON} {SCRIPTS}/transform_load.py {PROJECT_ROOT} "
            "\"{{ ti.xcom_pull(task_ids='extract') }}\""
        ),
    )

    extract >> transform_load


with DAG(
    dag_id="traffic_daily_maintenance",
    default_args=default_args,
    start_date=pendulum.datetime(2025, 1, 1, tz="Europe/Budapest"),
    schedule="00 3 * * *",
    catchup=False,
    is_paused_upon_creation=True,
) as maintenance_dag:

    refresh_profiles = BashOperator(
        task_id="refresh_profiles",
        bash_command=f"{PYTHON} {SCRIPTS}/refresh_profiles.py {PROJECT_ROOT}",
    )

    cleanup_raw = BashOperator(
        task_id="cleanup_raw",
        bash_command=f"{PYTHON} {SCRIPTS}/cleanup_raw.py {PROJECT_ROOT} --keep-days 2",
    )


with DAG(
    dag_id="air_quality_daily",
    default_args=default_args,
    start_date=pendulum.datetime(2025, 1, 1, tz="Europe/Budapest"),
    schedule="00 6 * * *",
    catchup=False,
    is_paused_upon_creation=True,
) as air_quality_dag:

    load_air_quality = BashOperator(
        task_id="load_air_quality",
        bash_command=f"{PYTHON} {SCRIPTS}/air_quality.py {PROJECT_ROOT}",
    )

with DAG(
    dag_id="osm_poi_monthly",
    default_args=default_args,
    start_date=pendulum.datetime(2025, 1, 1, tz="Europe/Budapest"),
    schedule="00 6 1 * *",
    catchup=False,
    is_paused_upon_creation=True,
) as osm_poi_dag:

    load_osm_poi = BashOperator(
        task_id="load_osm_poi",
        bash_command=f"{PYTHON} {SCRIPTS}/osm_poi.py {PROJECT_ROOT}",
    )

    load_osm_routes = BashOperator(
        task_id="load_osm_routes",
        bash_command=f"{PYTHON} {SCRIPTS}/osm_routes.py {PROJECT_ROOT}",
    )

    load_osm_poi >> load_osm_routes
