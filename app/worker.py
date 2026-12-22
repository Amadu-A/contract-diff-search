# app/worker.py
"""Точка входа ограниченного Celery worker из той же кодовой базы монолита."""

import sys

from app.infrastructure.queue import make_celery
from app.observability import configure_logging
from app.runtime import configure_native_threads
from app.settings import Settings

settings = Settings()
configure_native_threads(settings)
configure_logging(settings.log_level)
celery_app = make_celery(settings)


@celery_app.task(name="contract_diff.process")
def process(job_id: str) -> None:
    """Передаёт доставленный UUID единому use-case с атомарным захватом задания."""
    from app.bootstrap import build_service

    build_service(settings).process(job_id)


def main() -> None:
    """Ограничивает число процессов значением Pydantic settings и отключает лишний обмен."""
    excel = sys.argv[1:] == ["excel"]
    queue = settings.excel_queue_name if excel else settings.queue_name
    concurrency = settings.excel_worker_concurrency if excel else settings.worker_concurrency
    celery_app.worker_main(
        [
            "worker",
            f"--loglevel={settings.log_level}",
            f"--concurrency={concurrency}",
            f"--queues={queue}",
            "--hostname=excel@%h" if excel else "--hostname=celery@%h",
            "--without-gossip",
            "--without-mingle",
        ]
    )


if __name__ == "__main__":
    main()
