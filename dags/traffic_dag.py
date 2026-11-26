from airflow import DAG
from airflow.providers.standard.operators.bash import BashOperator
from airflow.models import Variable
from datetime import timedelta
import os

import pendulum
import requests
from dotenv import dotenv_values

PROJECT_ROOT = Variable.get("PROJECT_ROOT")
PYTHON = os.getenv("PYTHON_PATH", "python")
SCRIPTS = f"{PROJECT_ROOT}/scripts"


def notify_failure(context):
    """Hiba esetén push értesítés az ntfy.sh-n keresztül (telefonos app is van hozzá).

    A témanevet a .env NTFY_TOPIC sora adja; ha nincs megadva, csak a logba ír.
    A témanév nyilvános csatorna: legyen hosszú és véletlenszerű.
    """
    ti = context.get("task_instance") or context.get("ti")
    dag_id = getattr(ti, "dag_id", "?")
    task_id = getattr(ti, "task_id", "?")
    message = f"Airflow hiba: {dag_id} / {task_id}"

    topic = dotenv_values(os.path.join(PROJECT_ROOT, ".env")).get("NTFY_TOPIC")
    if not topic:
        print(message, "(NTFY_TOPIC not set, no notification sent)")
        return

    try:
        requests.post(
            f"https://ntfy.sh/{topic}",
            data=message.encode("utf-8"),
            headers={"Title": "Traffic ETL", "Priority": "high"},
            timeout=10,
        )
    except requests.RequestException as e:
        print("Failed to send notification:", e)


default_args = {
    "retries": 1,
    "retry_delay": timedelta(minutes=2),
    "on_failure_callback": notify_failure,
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
    schedule="17 3 * * *",  # minden nap 03:17-kor, budapesti idő szerint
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
