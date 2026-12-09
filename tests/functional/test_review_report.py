# tests/functional/test_review_report.py
"""Отмеченные логические строки: настоящий PDF, сохранённые факты, права и ограничения."""

import io
import time
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient
from pydantic import SecretStr
from pypdf import PdfReader

from app.domain.models import Difference, VisualRegion
from app.infrastructure.exports import DocumentExporter
from app.web.api import INTEGRATION, create_app
from tests.factories import pdf
from tests.functional.test_comparison_report import report_job

pytest_plugins = ("tests.functional.test_lifecycle",)


def test_handwritten_warning_is_visible_in_report_when_ordinary_warnings_hidden(
    client, service, tmp_path
):
    """Важная оговорка скачивается с честным статусом, обычный OCR-шум скрыт."""
    job_id = report_job(client, service, tmp_path)
    result = service.storage.restore_result(job_id)
    result.differences = [
        Difference(
            "hand-note",
            "unverified_region",
            "Новая рукописная отметка — важно проверить",
            new_text="Содержательная рукописная отметка: требуется прочитать исходное изображение",
            new_regions=[VisualRegion(1, 50, 100, 300, 150)],
            status="unverified",
            subcategories=["handwritten_content"],
            unverified_reason="unreadable_image",
        ),
        Difference(
            "noise",
            "unverified_region",
            "ОБЫЧНЫЙ_ШУМ_OCR",
            new_text="ОБЫЧНЫЙ_ШУМ_OCR",
            status="unverified",
        ),
    ]
    service.storage.write_result(job_id, result)
    base = f"/api/v1/comparisons/{job_id}"
    response = client.get(base + "/differences?view=review&show_unverified=false&bucket=content")
    assert response.status_code == 200
    data = response.json()
    assert data["statistics"]["total"] == 0
    assert data["items"][0]["important"]
    assert len(data["items"]) == 1
    report = client.get(base + "/report?view=review&show_unverified=false&bucket=content")
    assert report.status_code == 200
    text = "\n".join(page.extract_text() for page in PdfReader(io.BytesIO(report.content)).pages)
    text = " ".join(text.split())
    assert "Результаты сравнения" in text
    assert "Выявлено 0 подтверждённых различий." in text
    assert "В отчёт включены подтверждённые изменения." in text
    assert "Покрытие сравнения неполное" not in text
    assert "Записей, требующих проверки" not in text
    assert "рукописная отметка" in text
    assert "Не подтверждено" in text
    assert "ОБЫЧНЫЙ_ШУМ_OCR" not in text
    assert "Требуют проверки — не подтверждены" not in text
    report = client.get(base + "/report?view=review&show_unverified=true")
    assert report.status_code == 200
    text = " ".join(
        " ".join(
            page.extract_text() for page in PdfReader(io.BytesIO(report.content)).pages
        ).split()
    )
    assert "Выявлено 0 подтверждённых различий." in text
    assert "Требуют проверки — не подтверждены" in text
    assert "ОБЫЧНЫЙ_ШУМ_OCR" in text
    assert "включено в отчёт:" not in text


def review_ids(client, base):
    """Получает действующие идентификаторы из той же проекции, что показывает UI."""
    response = client.get(base + "/differences?view=review")
    assert response.status_code == 200, response.text
    return [item["review_id"] for item in response.json()["items"]]


def test_important_report_note_precedes_signatures_without_duplicate_title(
    client, service, tmp_path
):
    """Важное предупреждение находится в начале PDF; название графики не повторяется в ячейке."""
    job_id = report_job(client, service, tmp_path)
    result = service.storage.restore_result(job_id)
    result.differences = [
        Difference(
            "note",
            "unverified_region",
            "Важная рукописная оговорка",
            new_text="Нужно прочитать исходник",
            status="unverified",
            subcategories=["handwritten_content"],
        ),
        Difference(
            "stamp",
            "graphic_added",
            "ТЕСТОВАЯПЕЧАТЬ",
            new_text="Цветная печать",
            new_regions=[VisualRegion(1, 50, 100, 150, 200)],
        ),
    ]
    service.storage.write_result(job_id, result)
    response = client.get(
        f"/api/v1/comparisons/{job_id}/report?view=review&show_unverified=false&bucket=content&bucket=signatures"
    )
    assert response.status_code == 200
    text = " ".join(
        " ".join(p.extract_text() for p in PdfReader(io.BytesIO(response.content)).pages).split()
    )
    assert text.index("Важные непроверенные отметки") < text.index("Подписи и печати —")
    assert "Не подтверждено" in text
    assert text.replace(" ", "").count("ТЕСТОВАЯПЕЧАТЬ") == 1


def test_marked_uses_saved_rows_ignores_filters_and_keeps_raw_contract(client, service, tmp_path):
    """POST не вызывает OCR/VLM; одинаковые ID допустимы, неподтверждённые строки недоступны."""
    job_id = report_job(client, service, tmp_path)
    result = service.storage.restore_result(job_id)
    result.differences += [
        Difference("ai", "text_modified", "ИИ", "AI_BEFORE", "AI_AFTER", source="ai"),
        Difference("u", "unverified_region", "Сомнение", "UNVERIFIED", status="unverified"),
    ]
    service.storage.write_result(job_id, result)
    base = f"/api/v1/comparisons/{job_id}"
    saved = service.storage.read_result(job_id)
    ids = review_ids(client, base)

    def forbidden(*args, **kwargs):
        """Экспорт использует исключительно сохранённые доказательства."""
        raise AssertionError("Повторная обработка при экспорте")

    service.extractor.extract = service.verifier.verify = service.publisher.publish = forbidden
    response = client.post(base + "/report/marked?bucket=none", json=ids + ids)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    text = "".join(page.extract_text() for page in PdfReader(io.BytesIO(response.content)).pages)
    assert "Выявлено 2 подтверждённых различия." in text
    assert "70%" in text and "50%" in text and "AI_BEFORE" in text and "AI_AFTER" in text
    assert "UNVERIFIED" not in text
    assert service.storage.read_result(job_id) == saved
    raw = client.get(base + "/differences").json()["items"]
    assert all("review_id" not in item for item in raw)
    warning = client.get(
        base + "/differences?view=review&show_unverified=true&bucket=unverified"
    ).json()["items"][0]
    assert client.post(base + "/report/marked", json=[warning["review_id"]]).status_code == 409
    result.differences[0].new_text = "99%"
    service.storage.write_result(job_id, result)
    assert client.post(base + "/report/marked", json=ids).status_code == 409


def test_marked_bounds_csrf_readiness_owner_and_ttl(client, service, settings, tmp_path):
    """Нет пустого/огромного выбора, чужих данных, CSRF или экспорта промежуточной ревизии."""
    job_id = report_job(client, service, tmp_path)
    base = f"/api/v1/comparisons/{job_id}"
    path = base + "/report/marked"
    ids = review_ids(client, base)
    for payload in ([], ["r-" + "z" * 64], ["r-" + "a" * 64] * 2001, {"ids": ids}):
        assert client.post(path, json=payload).status_code == 422
    assert client.post(path, content=b" " * (256 * 1024 + 1)).status_code == 413
    assert (
        client.post(path, json=ids, headers={"Origin": "https://foreign.invalid"}).status_code
        == 403
    )
    client.headers.pop("X-Requested-With")
    assert client.post(path, json=ids).status_code == 403
    client.headers["X-Requested-With"] = "ContractDiff"
    with TestClient(create_app(settings, service)) as stranger:
        stranger.get("/")
        assert stranger.post(
            path, json=ids, headers={"X-Requested-With": "ContractDiff"}
        ).status_code in {403, 404}
    service.repository.update(job_id, status="processing")
    assert client.post(path, json=ids).status_code == 409
    service.repository.update(job_id, status="completed", expires=time.time() - 1)
    assert client.post(path, json=ids).status_code == 410


def test_telegram_read_only_can_download_marked_without_write_permissions(
    settings, service, tmp_path
):
    """Read-only сессия скачивает PDF, сохраняя запрет повторного анализа и удаления."""
    token = "synthetic-review-token-" + "x" * 32
    settings.telegram_integration_token = SecretStr(token)
    settings.public_base_url = "http://192.168.55.3:8082"
    data = pdf(tmp_path / "source.pdf", ["Source"]).read_bytes()
    with TestClient(create_app(settings, service)) as bot:
        bot.headers["Authorization"] = "Bearer " + token
        job_id = bot.post(
            INTEGRATION,
            files={side: (side + ".pdf", data) for side in ("old", "new")},
            headers={"Idempotency-Key": "marked-report"},
        ).json()["job_id"]
        service.process(job_id)
        service.exporter = DocumentExporter(None)
        link = bot.post(f"{INTEGRATION}/{job_id}/access-link").json()["url"]
    with TestClient(create_app(settings, service)) as viewer:
        viewer.get("/open")
        viewer.headers["X-Requested-With"] = "ContractDiff"
        response = viewer.post(
            "/api/v1/result-access", json={"ticket": parse_qs(urlsplit(link).fragment)["ticket"][0]}
        )
        assert response.status_code == 200
        base = f"/api/v1/comparisons/{job_id}"
        assert (
            viewer.post(base + "/report/marked", json=review_ids(viewer, base)).status_code == 200
        )
        assert viewer.post(base + "/ai/retry").status_code in {403, 404}
        assert viewer.delete(base).status_code in {403, 404}
