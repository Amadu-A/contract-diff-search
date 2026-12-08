# tests/unit/test_runtime.py
"""Постоянные лимиты нативных потоков и лёгкая адресная проверка живого worker."""

import os
import subprocess
import sys
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app import worker_health
from app.domain.models import PROCESSING_GRACE_SECONDS
from app.infrastructure.queue import CeleryPublisher, make_celery
from app.runtime import configure_native_threads
from app.settings import Settings


def test_invalid_integration_secret_is_not_reflected_in_configuration_error():
    """Ошибки запуска из-за слабого секрета не включают его значение в диагностический текст."""
    secret = "private-short-value"
    with pytest.raises(ValidationError) as failure:
        Settings(_env_file=None, telegram_integration_token=secret)
    assert secret not in str(failure.value)


def test_broker_expiration_and_worker_time_limit_use_separate_settings(settings, monkeypatch):
    """Брокер получает лимит ожидания, а worker отсчитывает независимый лимит обработки."""
    settings.queue_wait_seconds = 171
    settings.job_timeout_seconds = 317
    celery = make_celery(settings)
    sent = []
    monkeypatch.setattr(celery, "send_task", lambda *args, **kwargs: sent.append(kwargs))

    CeleryPublisher(celery, settings.queue_wait_seconds).publish("test-job")

    assert [request["expires"] for request in sent] == [171]
    assert celery.conf.task_soft_time_limit == 317
    assert celery.conf.task_time_limit == 317 + PROCESSING_GRACE_SECONDS


def test_native_limits_override_inherited_excessive_values(settings, monkeypatch):
    """Унаследованные 64 потока не проходят через валидированные настройки приложения."""
    names = (
        "OPENBLAS_NUM_THREADS",
        "OMP_NUM_THREADS",
        "MKL_NUM_THREADS",
        "NUMEXPR_NUM_THREADS",
        "BLIS_NUM_THREADS",
        "VECLIB_MAXIMUM_THREADS",
        "OMP_THREAD_LIMIT",
    )
    for name in names:
        monkeypatch.setenv(name, "64")
    configure_native_threads(settings)
    assert {os.environ[name] for name in names} == {"1"}


@pytest.mark.parametrize(
    "reply,expected",
    [
        ([{"celery@local": {"ok": "pong"}}], 0),
        ([{"celery@other": {"ok": "pong"}}], 1),
        ([], 1),
        ([{"celery@local": {"error": "busy"}}], 1),
    ],
)
def test_health_requires_pong_from_this_container(settings, monkeypatch, reply, expected):
    """Чужой healthy worker не маскирует неработающий worker текущего контейнера."""
    calls = []

    def ping(**kwargs):
        """Регистрирует целевое имя и ограниченное ожидание контрольного запроса."""
        calls.append(kwargs)
        return reply

    monkeypatch.setattr(worker_health, "Settings", lambda: settings)
    monkeypatch.setattr(worker_health, "gethostname", lambda: "local")
    monkeypatch.setattr(
        worker_health,
        "make_celery",
        lambda settings: SimpleNamespace(control=SimpleNamespace(ping=ping)),
    )
    assert worker_health.main() == expected
    assert calls == [
        {"destination": ["celery@local"], "timeout": settings.worker_health_timeout_seconds}
    ]


def test_health_import_does_not_load_native_ocr_libraries():
    """Отдельный процесс healthcheck не импортирует NumPy/SciPy/PDF и не создаёт их пулы."""
    code = "import sys; import app.worker_health; assert not {'numpy','scipy','app.infrastructure.pdf','app.bootstrap','app.infrastructure.ocr'} & sys.modules.keys()"
    completed = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=15
    )
    assert completed.returncode == 0, completed.stderr


def test_asgi_limits_are_applied_before_importing_pdf_transport():
    """Даже прямой ASGI-импорт применяет лимит до загрузки адаптера с нативными библиотеками."""
    code = """import os, sys, types
module=types.ModuleType('app.web.api')
def attribute(name):
    if name!='create_app': raise AttributeError(name)
    assert os.environ['OPENBLAS_NUM_THREADS']=='1'
    return lambda settings: 'configured-before-pdf'
module.__getattr__=attribute
sys.modules['app.web.api']=module
import app.main
assert app.main.app=='configured-before-pdf'
"""
    completed = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=15,
        env=dict(os.environ, OPENBLAS_NUM_THREADS="64", NATIVE_THREADS="1"),
    )
    assert completed.returncode == 0, completed.stderr
