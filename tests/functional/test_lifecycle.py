# tests/functional/test_lifecycle.py
"""Полный жизненный цикл HTTP и сценариев с настоящим SQLite/файловым хранилищем."""

import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.application.service import ComparisonService, Limits
from app.domain.models import PROCESSING_GRACE_SECONDS, ComparisonJob, DocumentError, JobStatus
from app.infrastructure.repository import SqliteJobRepository
from app.infrastructure.storage import FileStorage
from app.settings import Settings
from app.web.api import create_app
from tests.factories import pdf, version
from tests.fakes import FailingVerifier, FakeExporter, FakeExtractor, RecordingPublisher


@pytest.fixture
def service(settings):
    """Собирает реальное временное хранение и независимые fake-порты конвейера."""
    return ComparisonService(
        SqliteJobRepository(settings.data_dir / "metadata.sqlite3"),
        FileStorage(settings),
        RecordingPublisher(),
        FakeExtractor(version(["2.2. Аванс 70%"]), version(["2.2. Аванс 50%"])),
        FakeExporter(),
        FailingVerifier(),
        Limits(10, 2, 3600, 60),
    )


@pytest.fixture
def client(settings, service):
    """Открывает браузерную сессию и применяет настоящий CSRF-контракт."""
    with TestClient(create_app(settings, service)) as client:
        client.get("/")
        client.headers["X-Requested-With"] = "ContractDiff"
        yield client


def upload(client, tmp_path, use_ai=False):
    """Передаёт два валидных PDF; обработка остаётся отдельным действием worker."""
    path = pdf(tmp_path / "input.pdf", ["Synthetic document"])
    data = path.read_bytes()
    return client.post(
        "/api/v1/comparisons",
        files={
            "old": ("our.pdf", data, "application/pdf"),
            "new": ("partner.pdf", data, "application/pdf"),
        },
        data={"use_ai": str(use_ai).lower()},
    )


def test_end_to_end_status_result_filters_search_and_delete(client, service, tmp_path):
    """Загрузка→очередь→worker→детали→удаление без синхронной обработки в POST."""
    response = upload(client, tmp_path)
    assert response.status_code == 202, response.text
    job = response.json()
    assert job["status"] == "queued"
    assert "owner" not in job and "lease" not in job
    service.process(job["id"])
    base = f"/api/v1/comparisons/{job['id']}"
    assert client.get(base).json()["status"] == "completed"
    summary = client.get(base + "/result").json()
    assert summary["statistics"]["total"] == 1
    assert "pdf" not in summary["documents"]["old"]
    differences = client.get(base + "/differences?category=number_modified").json()
    difference = differences["items"][0]
    assert difference["old_text"] == "70%" and difference["new_text"] == "50%"
    assert client.get(base + "/differences/" + difference["id"]).status_code == 200
    assert client.get(base + "/search/new?q=50").json()["items"][0]["regions"]
    assert client.get(base + "/regions/new/1").json()["items"]
    assert client.get(base + "/correspondence/old/1").json()["page"] == 1
    assert client.get(base + "/export/old").status_code == 409
    assert client.delete(base).status_code == 204
    assert client.get(base).status_code == 410
    assert not service.storage.directory(job["id"]).exists()


def test_all_active_uncertainties_share_filters_statistics_and_visibility(
    client, service, tmp_path
):
    """Оба фильтра включают неоднозначности, OCR и гипотезы ИИ; архив и подтверждённые факты отделены."""
    from app.domain.models import Difference

    job_id = upload(client, tmp_path).json()["id"]
    service.process(job_id)
    result = service.storage.restore_result(job_id)
    result.differences = [
        Difference("A", "ambiguous_match", "Неоднозначно", status="ambiguous"),
        Difference("L", "ambiguous_match", "Старый ошибочный статус", status="confirmed"),
        Difference("U", "unverified_region", "Пробел покрытия", status="unverified"),
        Difference("O", "number_modified", "Неуверенное OCR", status="unverified"),
        Difference("I", "text_modified", "Гипотеза ИИ", status="needs_review", source="ai"),
        Difference("F", "number_modified", "Подтверждено", status="confirmed"),
        Difference("X", "ambiguous_match", "Архив", status="ambiguous", active=False),
    ]
    service.storage.write_result(job_id, result)
    base = f"/api/v1/comparisons/{job_id}"
    summary = client.get(base + "/result").json()
    assert summary["statistics"]["unverified"] == 5
    assert summary["statistics"]["ambiguous"] == 2
    assert summary["statistics"]["total"] == 1
    expected = {"A", "L", "U", "O", "I"}
    for query in (
        "category=unverified_region",
        "status=unverified",
        "category=unverified_region&status=unverified",
    ):
        data = client.get(base + "/differences?" + query).json()
        assert {item["id"] for item in data["items"]} == expected
        assert data["total"] == 5
        hidden = client.get(base + "/differences?" + query + "&show_unverified=false").json()
        assert hidden == {"total": 0, "items": []}
    ambiguous = client.get(base + "/differences?category=ambiguous_match").json()
    assert {item["id"] for item in ambiguous["items"]} == {"A", "L"}
    confirmed = client.get(base + "/differences?status=confirmed").json()
    assert [item["id"] for item in confirmed["items"]] == ["F"]
    assert client.get(base + "/differences?status=unverified&offset=2&limit=2").json()["total"] == 5
    assert service.storage.restore_result(job_id).differences[0].status == "ambiguous"


def test_foreign_session_and_csrf(client, service, settings, tmp_path):
    """UUID без правильной cookie не даёт доступ; изменяющие межсайтовые запросы закрыты."""
    job = upload(client, tmp_path).json()
    with TestClient(create_app(settings, service)) as foreign:
        foreign.get("/")
        assert foreign.get(f"/api/v1/comparisons/{job['id']}").status_code == 404
        assert foreign.delete(f"/api/v1/comparisons/{job['id']}").status_code == 403
    response = client.post(
        f"/api/v1/comparisons/{job['id']}/cancel", headers={"Origin": "https://attacker.invalid"}
    )
    assert response.status_code == 403


def test_ai_failure_retains_main_result(client, service, tmp_path):
    """Таймаут VLM оставляет детерминированное различие и отдельный failed-статус ИИ."""
    job = upload(client, tmp_path, True).json()
    service.process(job["id"])
    base = f"/api/v1/comparisons/{job['id']}"
    assert client.get(base).json()["status"] == "completed_with_warnings"
    data = client.get(base + "/result").json()
    assert data["ai_status"] == "failed" and data["statistics"]["total"] == 1


def test_cancel_and_duplicate_delivery(client, service, tmp_path):
    """Отмена до старта и повторная доставка завершённой задачи не запускают извлечение заново."""
    job = upload(client, tmp_path).json()
    base = f"/api/v1/comparisons/{job['id']}"
    assert client.post(base + "/cancel").json()["status"] == "cancelled"
    service.process(job["id"])
    assert service.extractor.calls == 0
    second = upload(client, tmp_path).json()
    service.process(second["id"])
    service.process(second["id"])
    assert service.extractor.calls == 2


def test_expiry_and_stale_recovery(client, service, tmp_path):
    """TTL закрывает API и удаляет файлы; зависший worker получает контролируемый failed."""
    job = upload(client, tmp_path).json()
    service.process(job["id"])
    service.repository.update(job["id"], expires=time.time() - 1)
    assert client.get(f"/api/v1/comparisons/{job['id']}").status_code == 410
    service.cleanup()
    assert service.repository.get(job["id"]).status == JobStatus.EXPIRED
    assert not service.storage.directory(job["id"]).exists()


def test_wait_processing_and_retention_have_separate_deadlines(
    client, service, tmp_path, monkeypatch
):
    """Ожидание расходует только свой бюджет, а хранение отсчитывается после обработки."""
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    service.limits = replace(service.limits, queue_wait=120, timeout=60, retention=300)
    original = now
    job_id = upload(client, tmp_path).json()["id"]
    base = f"/api/v1/comparisons/{job_id}"
    assert service.repository.get(job_id).expires == original + 120

    now = original + 100
    service.cleanup()
    assert client.get(base).json()["status"] == JobStatus.QUEUED
    assert service.repository.claim(job_id, "lease", 120, 60 + PROCESSING_GRACE_SECONDS)
    assert service.repository.get(job_id).expires == now + 60 + PROCESSING_GRACE_SECONDS

    now = original + 121
    service.cleanup()
    assert client.get(base).json()["status"] == JobStatus.PROCESSING

    now = original + 176
    service.cleanup()
    assert client.get(base).json()["status"] == JobStatus.FAILED
    assert service.repository.get(job_id).expires == now + 300
    assert not service.storage.directory(job_id).exists()

    now += 301
    service.cleanup()
    assert client.get(base).status_code == 410


@pytest.mark.parametrize("legacy", [False, True])
def test_expired_queue_delivery_does_not_start_worker(
    client, service, tmp_path, monkeypatch, legacy
):
    """Просроченная доставка безопасна до запуска уборки, включая записи прежней версии."""
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    service.limits = replace(service.limits, queue_wait=30, timeout=300)
    job_id = upload(client, tmp_path).json()["id"]
    if legacy:
        service.repository.update(job_id, expires=now + 7200)
    now += 31
    service.process(job_id)
    assert service.extractor.calls == 0
    service.cleanup()
    current = service.repository.get(job_id)
    assert current.status == JobStatus.FAILED
    assert current.error == "Превышен срок ожидания в очереди"
    assert not service.storage.directory(job_id).exists()


def test_cleanup_does_not_replace_concurrent_completion(client, service, tmp_path, monkeypatch):
    """Завершение, успевшее после чтения выборки очистки, сохраняет каталог и новый TTL."""
    job_id = upload(client, tmp_path).json()["id"]
    repository = service.repository
    assert repository.claim(job_id, "lease", 3600, 3600)
    repository.update(job_id, expires=time.time() - 1)
    find_due = repository.due

    def due(*args):
        """Фиксирует завершение после получения устаревшей выборки."""
        candidates = find_due(*args)
        assert repository.finish(job_id, "lease", JobStatus.COMPLETED, time.time() + 3600)
        return candidates

    monkeypatch.setattr(repository, "due", due)
    service.cleanup()
    assert repository.get(job_id).status == JobStatus.COMPLETED
    assert service.storage.directory(job_id).is_dir()


def test_delete_after_concurrent_claim_keeps_active_files(client, service, tmp_path, monkeypatch):
    """Удаление перечитывает фактического владельца файлов при конкурентном старте."""
    job_id = upload(client, tmp_path).json()["id"]
    repository = service.repository
    update_job = repository.update

    def update(identifier, *, expected=None, **changes):
        """При первом запросе на удаление worker захватывает ещё ожидающее задание."""
        if expected is not None and expected.status == JobStatus.QUEUED:
            assert repository.claim(job_id, "lease", 3600, 3600)
        return update_job(identifier, expected=expected, **changes)

    monkeypatch.setattr(repository, "update", update)
    base = f"/api/v1/comparisons/{job_id}"
    assert client.delete(base).status_code == 204
    assert client.get(base).status_code == 410
    assert service.storage.directory(job_id).is_dir()


def test_global_capacity_100_is_atomic_and_releases_on_delete_and_ttl(service):
    """Параллельная бронь учитывает завершённые результаты и освобождает места после очистки."""
    maximum = Settings(_env_file=None, max_jobs=100).max_jobs
    repository = service.repository

    def reserve(_):
        """Создаёт метаданные отдельного владельца, возвращая принятую бронь."""
        now, job_id = time.time(), str(uuid4())
        job = ComparisonJob(
            job_id, job_id, JobStatus.COMPLETED, "Готово", now, now, now + 3600, False, "", ""
        )
        try:
            repository.create(job, maximum, 2)
        except DocumentError as exc:
            assert exc.status_code == 429 and exc.code == "job_limit"
            return None
        return job_id

    with ThreadPoolExecutor(max_workers=8) as executor:
        accepted = [job_id for job_id in executor.map(reserve, range(104)) if job_id]
    assert len(accepted) == 100
    assert reserve(None) is None

    repository.update(accepted[0], status=JobStatus.EXPIRED, expires=time.time())
    repository.update(accepted[1], expires=time.time() - 1)
    service.cleanup()
    assert reserve(None) and reserve(None)
    assert reserve(None) is None


def test_bad_format_and_broker_failure_clean_up(client, service, tmp_path):
    """Отказ формата либо публикации не оставляет принятые договоры в хранилище."""
    bad = client.post(
        "/api/v1/comparisons", files={"old": ("x.pdf", b"not PDF"), "new": ("y.pdf", b"not PDF")}
    )
    assert bad.status_code == 422

    def fail(job_id):
        """Воспроизводит недоступный общий брокер после сохранения файлов."""
        raise DocumentError("Очередь недоступна")

    service.publisher.publish = fail
    assert upload(client, tmp_path).status_code == 422
    assert list(service.storage.root.iterdir()) == []
