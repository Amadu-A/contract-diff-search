# tests/browser/test_ui.py
"""Браузерные сценарии с реальными PDF-адаптерами и локальной тестовой доставкой.

Тестовая очередь выполняет настоящий use-case вне HTTP-потока. Соединение
с общим RabbitMQ проверяется отдельно и этим тестом не подтверждается.
"""

import hashlib
import json
import re
import shutil
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Thread
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import uvicorn
from pydantic import SecretStr
from pypdf import PdfReader

from app.application.ai_review import AILimits, AIReviewCoordinator
from app.application.golden import validate_matrix
from app.bootstrap import build_service
from app.settings import ROOT
from app.web.api import create_app
from tests.factories import pdf
from tests.unit.test_ai_review import Reviewer

pytestmark = pytest.mark.browser


def choose_categories(page, *categories):
    """Выбирает несколько категорий через настоящие checkbox-события без подмены HTTP."""
    for checkbox in page.locator("[data-category-filter]").all():
        checkbox.set_checked(checkbox.get_attribute("value") in categories)


def set_ai(page, enabled):
    """Меняет дополнительную настройку через справку, сохраняя основной экран компактным."""
    page.locator("[data-help]").click()
    page.locator("[data-ai-unverified]").set_checked(enabled)
    page.get_by_role("button", name="Понятно", exact=True).click()


def test_unverified_filters_include_ambiguous_matches_without_design_changes(
    live_server, browser_page, tmp_path
):
    """Категория и статус показывают те же неоднозначности, что счётчик; выключатель скрывает их."""
    from playwright.sync_api import expect

    from tests.factories import version
    from tests.fakes import FakeExtractor

    url, service = live_server
    old = version(["2.2. Аванс 70%", "3.1. Товар поставляется в течение 30 дней"], "pdf")
    new = version(
        [
            "2.2. Аванс 50%",
            "3.1. Товар поставляется в течение 31 дней",
            "3.1. Товар поставляется в течение 32 дней",
        ],
        "pdf",
    )
    path = pdf(tmp_path / "input.pdf", ["2.2. Advance payment"], pages=3)
    old.pdf = new.pdf = str(path)
    service.extractor = FakeExtractor(old, new)
    page = browser_page
    page.goto(url)
    for side in ("old", "new"):
        page.locator(f"[data-upload={side}] [data-file-input]").set_input_files(str(path))
    page.locator("[data-start]").click()
    expect(page.locator("[data-stage]")).to_have_text("Сравнение завершено.", timeout=60000)
    confirmation = page.locator("[data-confirmed-summary]")
    expect(confirmation).to_have_text("Найдено 1 подтверждённое различие.")
    warning = page.locator("[data-warning-text]")
    expect(warning).to_be_hidden()
    page.get_by_text("Подробности проверки", exact=True).click()
    expect(warning).to_have_text("Некоторые фрагменты требуют визуальной проверки.")
    page.locator("[data-filter-toggle]").click()
    choose_categories(page, "unverified_region")
    expect(page.locator("[data-differences] [data-index]")).to_have_count(3)
    expect(page.locator("[data-detail-reason]")).to_contain_text("Недостаточно доказательств")
    choose_categories(page, "ambiguous_match")
    expect(page.locator("[data-differences] [data-index]")).to_have_count(3)
    choose_categories(page)
    page.locator("[data-status-filter]").select_option("unverified")
    expect(page.locator("[data-differences] [data-index]")).to_have_count(3)
    page.locator("[data-show-unverified-toggle]").uncheck()
    expect(page.locator("[data-differences] [data-index]")).to_have_count(1)
    expect(warning).to_be_visible()
    expect(confirmation).to_have_text("Найдено 1 подтверждённое различие.")

    report = page.locator("[data-export-report]")
    for show in (False, True, False):
        page.locator("[data-show-unverified-toggle]").set_checked(show)
        expect(report).to_have_attribute(
            "href", __import__("re").compile(rf"show_unverified={str(show).lower()}(?:&|$)")
        )
        with page.expect_download() as downloaded:
            report.click()
        output = tmp_path / f"visibility-{show}.pdf"
        downloaded.value.save_as(output)
        text = "".join(p.extract_text() for p in PdfReader(output).pages)
        assert ("Товар" in text) == show
        assert "70%" in text and "50%" in text
        expect(warning).to_be_visible()
    page.locator("[data-show-unverified]").click()
    expect(report).to_have_attribute(
        "href", __import__("re").compile(r"show_unverified=true(?:&|$)")
    )


def test_report_button_alignment_download_and_reset(live_server, browser_page, tmp_path):
    """Одна новая кнопка стоит под списком на уровне PDF, скачивает отчёт и очищается при сбросе."""
    from playwright.sync_api import expect

    page = browser_page
    url, _ = live_server
    page.goto(url)
    button = page.locator("[data-export-report]")
    expect(page.locator(".header__guest")).to_have_count(0)
    expect(page.locator("[data-notifications]")).to_be_hidden()
    expect(page.locator(".ai-modes")).to_be_hidden()
    expect(page.locator(".upload__symbol")).to_have_count(2)
    expect(page.locator(".viewer__icon, .upload__file-icon")).to_have_count(0)
    uploads_box = page.locator(".comparison-form__uploads").bounding_box()
    start_box = page.locator("[data-start]").bounding_box()
    assert start_box["x"] >= uploads_box["x"] + uploads_box["width"]
    expect(button).not_to_have_attribute("href")
    page.locator("[data-filter-toggle]").click()
    page.locator("[data-show-unverified-toggle]").uncheck()
    for side, amount in (("old", 70), ("new", 50)):
        path = pdf(tmp_path / f"{side}.pdf", [f"2.2. Advance payment is {amount}%."])
        page.locator(f"[data-upload={side}] [data-file-input]").set_input_files(str(path))
    page.locator("[data-start]").click()
    expect(page.locator("[data-stage]")).to_have_text("Сравнение завершено.", timeout=60000)
    expect(page.locator("[data-confirmed-summary]")).to_have_text(
        "Найдено 1 подтверждённое различие."
    )
    expect(page.locator("[data-ai-retry-hint]")).to_be_hidden()
    expect(button).to_contain_text("Скачать отчёт")
    expect(button).to_have_attribute(
        "href", __import__("re").compile(r"show_unverified=false(?:&|$)")
    )
    report_box = button.bounding_box()
    pdf_box = page.locator("[data-viewer=old] [data-export-pdf]").bounding_box()
    marked_box = page.locator("[data-export-marked]").bounding_box()
    assert abs(report_box["y"] - marked_box["y"]) < 2
    assert marked_box["x"] < report_box["x"] and report_box["y"] < pdf_box["y"]
    with page.expect_download() as downloaded:
        button.click()
    output = tmp_path / "report.pdf"
    downloaded.value.save_as(output)
    assert "70%" in PdfReader(output).pages[0].extract_text()
    screenshots = ROOT / ".cache/report-qa"
    screenshots.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(screenshots / "button-desktop.png"), full_page=True)
    page.set_viewport_size({"width": 800, "height": 900})
    expect(button).to_be_visible()
    page.locator("[data-reset]").click()
    expect(page.locator("[data-confirmed-summary]")).to_be_hidden()
    expect(button).not_to_have_attribute("href")
    expect(button).to_have_attribute("aria-disabled", "true")


def test_processing_error_remains_visible(live_server, browser_page, tmp_path, monkeypatch):
    """Ошибка обработки до сохранения результата отображается вместо сообщения о завершении."""
    from playwright.sync_api import expect

    from app.domain.models import DocumentError

    url, service = live_server
    message = "Не удалось извлечь текст из документа"

    def fail(*args, **kwargs):
        raise DocumentError(message)

    monkeypatch.setattr(service.extractor, "extract", fail)
    path = pdf(tmp_path / "source.pdf", ["2.2. Advance payment is 70%."])
    page = browser_page
    page.goto(url)
    for side in ("old", "new"):
        page.locator(f"[data-upload={side}] [data-file-input]").set_input_files(str(path))
    page.locator("[data-start]").click()
    expect(page.locator("[data-stage]")).to_have_text(message, timeout=60000)
    expect(page.locator("[data-confirmed-summary]")).to_be_hidden()
    expect(page.locator("[data-export-report]")).to_have_attribute("aria-disabled", "true")


@pytest.mark.parametrize(
    "partner_format,pdf_failure", [("pdf", False), ("docx", False), ("pdf", True)]
)
def test_word_buttons_and_partial_notice_are_independent_of_pdf(
    live_server, browser_page, tmp_path, monkeypatch, partner_format, pdf_failure
):
    """Word имеет PDF+DOCX, PDF — одну кнопку; пропуск ИИ-заливки сообщается без блокировки DOCX."""
    from playwright.sync_api import expect

    from app.domain.models import Difference, DocumentError
    from tests.factories import docx

    url, service = live_server
    if not shutil.which(service.storage.settings.soffice_command):
        pytest.skip("Требуется LibreOffice")

    class Visual:
        """Добавляет подтверждённый визуальный объект без логического Word-якоря для проверки пропуска."""

        def verify(self, result, checkpoint, *, modes, job_id, persist):
            """Не обращается к VLM: проверяет контракт экспорта уже принятого системой факта."""
            result.differences.append(
                Difference(
                    "no-ooxml",
                    "graphic_modified",
                    "Объект без OOXML-якоря",
                    "Исходный визуальный объект",
                    "Новый визуальный объект",
                    old_element="G-unmapped",
                    new_element="G-unmapped",
                    source="ai",
                    verified_by="ai_visual",
                )
            )
            result.ai_status = "completed"
            persist(result)

    service.verifier = Visual()
    if pdf_failure:

        def fail(*args, **kwargs):
            """Воспроизводит сбой только скачиваемого PDF, не исходного preview."""
            raise DocumentError("Ошибка PDF-разметки")

        monkeypatch.setattr("app.infrastructure.exports._pdf_export", fail)
    a = docx(tmp_path / "ours.docx", ["2.2. Advance payment is 70%."])
    b = (pdf if partner_format == "pdf" else docx)(
        tmp_path / f"partner.{partner_format}", ["2.2. Advance payment is 50%."]
    )
    page = browser_page
    page.goto(url)
    page.locator("[data-upload=old] [data-file-input]").set_input_files(str(a))
    page.locator("[data-upload=new] [data-file-input]").set_input_files(str(b))
    set_ai(page, True)
    page.locator("[data-filter-toggle]").click()
    page.locator("[data-start]").click()
    expect(page.locator("[data-stage]")).to_contain_text(
        __import__("re").compile("Сравнение завершено|Фрагменты не удалось проверить"),
        timeout=60000,
    )
    for side, kind in (("old", "docx"), ("new", partner_format)):
        panel = page.locator(f"[data-viewer={side}]")
        expect(panel.locator("[data-export-pdf]")).to_have_text("Скачать PDF")
        button = panel.locator("[data-export-word]")
        if kind == "pdf":
            expect(button).to_be_hidden()
            continue
        expect(button).to_be_enabled()
        expect(button).to_have_text("Скачать DOCX")
        expect(panel.locator("[data-export-word-status]")).to_contain_text(
            "Не размечено изменений: 1 из 2"
        )
        with page.expect_download() as download:
            button.click()
        file = tmp_path / f"{side}-download.docx"
        download.value.save_as(file)
        from zipfile import ZipFile

        with ZipFile(file) as package:
            assert b"D4D8DE" in package.read("word/document.xml")
        page.locator("[data-show-unverified-toggle]").uncheck()
        expect(button).to_be_enabled()
        page.locator("[data-show-unverified-toggle]").check()
        if pdf_failure:
            expect(panel.locator("[data-export-pdf]")).to_have_attribute("aria-disabled", "true")


def test_external_bot_link_opens_ready_read_only_result(live_server, browser_page, tmp_path):
    """Новый браузер открывает готовый результат, очищает fragment и сохраняет просмотр/экспорт."""
    from playwright.sync_api import expect

    base, service = live_server
    settings = service.storage.settings
    token = "synthetic-integration-secret-" + "z" * 40
    settings.telegram_integration_token = SecretStr(token)
    settings.public_base_url = base
    data = [
        pdf(tmp_path / f"{side}.pdf", [f"2.2. Advance payment {amount} percent."]).read_bytes()
        for side, amount in (("old", 70), ("new", 50))
    ]
    with httpx.Client(base_url=base, headers={"Authorization": "Bearer " + token}) as bot:
        response = bot.post(
            "/api/v1/integrations/telegram/comparisons",
            headers={"Idempotency-Key": "browser-request-001"},
            files={"old": ("our.pdf", data[0]), "new": ("partner.pdf", data[1])},
        )
        assert response.status_code == 202, response.text
        job_id = response.json()["job_id"]
        endpoint = f"/api/v1/integrations/telegram/comparisons/{job_id}"
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            current = bot.get(endpoint).json()
            if current["result_ready"]:
                break
            time.sleep(0.1)
        assert current["result_ready"]
        link = bot.post(endpoint + "/access-link").json()["url"]
        assert bot.get(link).status_code == 200
    errors = []
    browser_page.on("pageerror", lambda error: errors.append(str(error)))
    browser_page.goto(link)
    expect(browser_page.locator('[data-stat="total"]')).to_have_text("1")
    expect(browser_page.locator("[data-read-only-note]")).to_be_visible()
    assert "ticket" not in browser_page.url and "#" not in browser_page.url
    assert f"job={job_id}" in browser_page.url
    expect(browser_page.locator("[data-reset]")).to_be_hidden()
    expect(browser_page.locator("[data-delete]")).to_be_hidden()
    expect(browser_page.locator("[data-start]")).to_be_hidden()
    browser_page.locator("[data-filter-toggle]").click()
    expect(browser_page.locator("[data-show-unverified-toggle]")).to_be_visible()
    expect(browser_page.locator(".viewer__region--selected")).to_have_count(2)
    assert browser_page.request.post(
        f"{base}/api/v1/comparisons/{job_id}/ai/retry", headers={"X-Requested-With": "ContractDiff"}
    ).status in {403, 404}
    for side in ("old", "new"):
        with browser_page.expect_download() as downloaded:
            browser_page.locator(f"[data-viewer={side}] [data-export-pdf]").click()
        path = tmp_path / f"download-{side}.pdf"
        downloaded.value.save_as(path)
        assert len(PdfReader(path).pages) == 1
    browser_page.reload()
    expect(browser_page.locator('[data-stat="total"]')).to_have_text("1")
    browser_page.locator("[data-show-unverified-toggle]").uncheck()
    expect(browser_page.locator("[data-export-report]")).to_have_attribute(
        "href", __import__("re").compile(r"show_unverified=false(?:&|$)")
    )
    with browser_page.expect_download() as downloaded:
        browser_page.locator("[data-export-report]").click()
    path = tmp_path / "telegram-report.pdf"
    downloaded.value.save_as(path)
    assert "70" in PdfReader(path).pages[0].extract_text()
    expect(browser_page.locator('[data-stat="total"]')).to_have_text("1")
    assert not errors


class TestPublisher:
    """Ограниченная тестовая доставка для проверки UI при отсутствии общего брокера."""

    __test__ = False

    def __init__(self, service):
        """Использует один независимый worker-поток, сохраняя асинхронность HTTP."""
        self.service = service
        self.pool = ThreadPoolExecutor(max_workers=1)

    def publish(self, job_id: str, *, spreadsheet: bool = False) -> None:
        """Запускает тот же production-use-case, подменяя только транспорт доставки."""
        self.pool.submit(self.service.process, job_id)


@pytest.fixture
def live_server(settings):
    """Поднимает изолированный ASGI-сервер на свободном localhost-порту."""
    service = build_service(settings)
    # Общий VLM проверяется отдельно: UI-тесты используют настоящий координатор
    # и тестовый порт, который сохраняет неопределённость, а не подтверждает её.
    service.verifier = AIReviewCoordinator(Reviewer(), AILimits())
    publisher = TestPublisher(service)
    service.publisher = publisher
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(
            create_app(settings, service),
            host="127.0.0.1",
            port=port,
            log_level="error",
            access_log=False,
        )
    )
    thread = Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    assert server.started
    yield f"http://127.0.0.1:{port}", service
    server.should_exit = True
    thread.join(timeout=10)
    publisher.pool.shutdown(wait=True, cancel_futures=True)


@pytest.fixture
def browser_page():
    """Создаёт отдельный headless-профиль; пользовательские вкладки и cookies не читаются."""
    playwright = pytest.importorskip("playwright.sync_api")
    executable = shutil.which("chromium") or shutil.which("google-chrome")
    installed = Path("C:/Program Files/Google/Chrome/Application/chrome.exe")
    if executable is None and installed.exists():
        executable = str(installed)
    with playwright.sync_playwright() as runtime:
        try:
            browser = runtime.chromium.launch(
                headless=True, executable_path=executable, args=["--disable-dev-shm-usage"]
            )
        except playwright.Error as exc:
            pytest.skip(f"Браузер Playwright не установлен: {str(exc)[:120]}")
        page = browser.new_page(viewport={"width": 1672, "height": 960}, accept_downloads=True)
        yield page
        browser.close()


def test_upload_compare_view_search_export_and_reset(live_server, browser_page, tmp_path):
    """Загрузка→worker→две страницы→детали→поиск→экспорт→сброс и адаптивность."""
    from playwright.sync_api import expect

    url, _ = live_server
    page = browser_page
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(url)
    expect(page.locator("[data-start]")).to_be_disabled()
    expect(page.locator("[data-ai]")).to_be_checked()
    expect(page.locator("[data-ai-full]")).to_have_count(0)
    screenshots = Path(".cache/screenshots")
    screenshots.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(screenshots / "empty.png"), full_page=True)
    old = pdf(tmp_path / "our.pdf", ["2.2. Advance payment is 70%."])
    new = pdf(tmp_path / "partner.pdf", ["2.2. Advance payment is 50%."])
    page.locator("[data-upload=old] [data-file-input]").set_input_files(str(old))
    page.locator("[data-upload=new] [data-file-input]").set_input_files(str(new))
    expect(page.locator("[data-start]")).to_be_enabled()
    page.locator("[data-start]").click()
    expect(page.locator("[data-stage]")).to_contain_text(
        __import__("re").compile("Сравнение завершено|Фрагменты не удалось проверить"),
        timeout=60000,
    )
    expect(page.locator("[data-stat=total]")).to_have_text("1")
    page.locator(".review-details > summary").click()
    expect(page.locator("[data-detail-old]")).to_have_text("70%")
    expect(page.locator("[data-detail-new]")).to_have_text("50%")
    for image in page.locator("[data-page-image]").all():
        expect(image).to_be_visible()
        image.evaluate("image => image.decode()")
    assert page.locator(".viewer__region--selected").count() == 2
    page.screenshot(path=str(screenshots / "comparison.png"), full_page=True)
    viewer = page.locator("[data-viewer=new]")
    viewer.locator("[data-zoom]").select_option("1.5")
    assert viewer.locator("[data-paper]").evaluate("p => p.style.width") == "150%"
    viewer.locator("[data-rotate]").click()
    assert "90deg" in viewer.locator("[data-paper]").get_attribute("style")
    viewer.locator("[data-search-toggle]").click()
    viewer.locator("[data-search-input]").fill("50")
    viewer.locator("[data-search-form]").get_by_role("button", name="Найти", exact=True).click()
    expect(viewer.locator("[data-search-count]")).to_have_text("1/1")
    page.locator("[data-filter-toggle]").click()
    choose_categories(page, "number_modified")
    expect(page.locator("[data-list-count]")).to_have_text("1")
    page.locator("[data-sync]").click()
    expect(page.locator("[data-sync]")).to_have_attribute("aria-pressed", "false")
    with page.expect_download() as download:
        viewer.locator("[data-export-pdf]").click()
    downloaded = tmp_path / "downloaded.pdf"
    download.value.save_as(str(downloaded))
    assert "50%" in PdfReader(downloaded).pages[0].extract_text()
    page.locator("[data-help]").click()
    expect(page.locator("[data-help-dialog]")).to_be_visible()
    page.get_by_role("button", name="Понятно", exact=True).click()
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert page.locator("[data-bucket-filter]").first.bounding_box()["height"] >= 12
    assert page.locator("[data-category-filter]").first.bounding_box()["height"] >= 12
    page.screenshot(path=str(screenshots / "mobile.png"), full_page=True)
    page.locator("[data-reset]").click()
    expect(page.locator("[data-start]")).to_be_disabled()
    expect(page.locator("[data-detail-body]")).to_be_hidden()
    assert not errors, errors


def test_invalid_file_and_api_error(live_server, browser_page, tmp_path):
    """Ошибки клиента и API остаются видимыми и не блокируют повторный запуск."""
    from playwright.sync_api import expect

    page = browser_page
    page.goto(live_server[0])
    invalid = tmp_path / "bad.exe"
    invalid.write_bytes(b"invalid")
    page.locator("[data-upload=old] [data-file-input]").set_input_files(str(invalid))
    expect(page.locator("[data-upload=old] [data-file-error]")).to_contain_text("DOC")
    valid = pdf(tmp_path / "valid.pdf", ["Safe data"])
    page.locator("[data-upload=old] [data-file-input]").set_input_files(str(valid))
    page.locator("[data-upload=new] [data-file-input]").set_input_files(str(valid))
    page.route(
        "**/api/v1/comparisons",
        lambda route: route.fulfill(status=422, json={"detail": "Тестовый отказ очереди"}),
    )
    page.locator("[data-start]").click()
    expect(page.locator("[data-toast]")).to_contain_text("Тестовый отказ очереди")
    expect(page.locator("[data-start]")).to_be_enabled()


def test_marked_rows_survive_pagination_and_filters_then_reset(live_server, browser_page, tmp_path):
    """Отметки на разных страницах списка экспортируются независимо от фильтра и очищаются при сбросе."""
    from playwright.sync_api import expect

    from tests.factories import version
    from tests.fakes import FakeExtractor

    url, service = live_server
    old, new = [
        version([f"{i}. Сумма платежа {base + i} рублей." for i in range(1, 202)], "pdf")
        for base in (10000, 20000)
    ]
    source = pdf(tmp_path / "many.pdf", ["Saved logical rows"])
    for document in (old, new):
        document.pages = document.pages[:1]
        document.pdf = str(source)
        for element in document.elements:
            element.words = [
                replace(word, region=replace(word.region, page=1)) for word in element.words
            ]
    service.extractor = FakeExtractor(old, new)
    page = browser_page
    page.goto(url)
    for side in ("old", "new"):
        page.locator(f"[data-upload={side}] [data-file-input]").set_input_files(str(source))
    page.locator("[data-start]").click()
    expect(page.locator("[data-stage]")).to_contain_text(
        __import__("re").compile("Сравнение завершено|Фрагменты не удалось проверить"),
        timeout=60000,
    )
    expect(page.locator("[data-mark-difference]")).to_have_count(200)
    page.locator("[data-mark-difference]").first.check()
    page.locator("[data-load-more]").click()
    expect(page.locator("[data-mark-difference]")).to_have_count(201)
    page.locator("[data-mark-difference]").last.check()
    expect(page.locator("[data-marked-count]")).to_have_text("2")
    page.locator("[data-filter-toggle]").click()
    choose_categories(page, "text_added")
    expect(page.locator("[data-list-count]")).to_have_text("0")
    expect(page.locator("[data-marked-count]")).to_have_text("2")
    with page.expect_download() as downloaded:
        page.locator("[data-export-marked]").click()
    path = tmp_path / "marked.pdf"
    downloaded.value.save_as(path)
    text = "".join(p.extract_text() for p in PdfReader(path).pages)
    assert all(value in text for value in ("10001", "20001", "10201", "20201"))
    assert "10002" not in text
    page.locator("[data-filter-reset]").click()
    expect(page.locator("[data-mark-difference]").first).to_be_checked()
    page.locator("[data-reset]").click()
    expect(page.locator("[data-export-marked]")).to_be_disabled()
    expect(page.locator("[data-marked-count]")).to_have_text("0")


def test_queue_deadline_waits_for_server_status(live_server, browser_page, tmp_path):
    """Истечение времени очереди не останавливает polling до ответа сервера."""
    from playwright.sync_api import expect

    from tests.fakes import RecordingPublisher

    url, service = live_server
    service.publisher = RecordingPublisher()
    page = browser_page
    page.goto(url)
    for side in ("old", "new"):
        path = pdf(tmp_path / f"{side}.pdf", ["Synthetic contract"])
        page.locator(f"[data-upload={side}] [data-file-input]").set_input_files(str(path))
    page.locator("[data-start]").click()
    expect(page.locator("[data-stage]")).to_have_text("В очереди")
    (job_id,) = service.publisher.ids
    status_url = f"{url}/api/v1/comparisons/{job_id}"
    with page.expect_response(status_url) as elapsed:
        service.repository.update(job_id, expires=time.time() - 1)
    assert elapsed.value.json()["expires"] < time.time()
    with page.expect_response(status_url, timeout=5000):
        expect(page.locator("[data-stage]")).to_have_text("В очереди")
    service.cleanup()
    expect(page.locator("[data-stage]")).to_have_text("Превышен срок ожидания в очереди")


@pytest.mark.parametrize("action", ["new_job", "delete", "ttl"])
def test_marked_selection_clears_on_lifecycle_changes(live_server, browser_page, tmp_path, action):
    """Новое задание, удаление и истечение TTL очищают прежний набор отметок и ссылок."""
    from playwright.sync_api import expect

    page = browser_page
    page.goto(live_server[0])
    for side, value in (("old", 70), ("new", 50)):
        source = pdf(tmp_path / f"{side}.pdf", [f"2.2. Advance payment {value}%."])
        page.locator(f"[data-upload={side}] [data-file-input]").set_input_files(str(source))
    page.locator("[data-start]").click()
    expect(page.locator("[data-stage]")).to_contain_text(
        __import__("re").compile("Сравнение завершено|Фрагменты не удалось проверить"),
        timeout=60000,
    )
    page.locator("[data-mark-difference]").first.check()
    expect(page.locator("[data-export-marked]")).to_be_enabled()
    if action == "ttl":
        page.clock.install()
        page.clock.fast_forward(3601 * 1000)
        expect(page.locator("[data-retention]")).to_contain_text("Срок хранения истёк")
    elif action == "delete":
        page.locator("[data-delete]").click()
    else:
        page.locator("[data-start]").click()
        expect(page.locator("[data-stage]")).to_contain_text(
            __import__("re").compile("Сравнение завершено|Фрагменты не удалось проверить"),
            timeout=60000,
        )
        expect(page.locator("[data-mark-difference]").first).not_to_be_checked()
    expect(page.locator("[data-marked-count]")).to_have_text("0")
    expect(page.locator("[data-export-marked]")).to_be_disabled()


@pytest.mark.parametrize("targeted,failure", [(False, False), (True, False), (True, True)])
def test_ai_controls_and_visibility_export_without_recomparison(
    live_server, browser_page, tmp_path, targeted, failure
):
    """Одна галочка включает только адресную проверку; видимость не меняет факты и оба PDF."""
    from playwright.sync_api import expect

    url, service = live_server
    reviewer = Reviewer()
    review = reviewer.review
    failures = {"enabled": failure, "unit": None}

    def review_with_failure(unit, old, new, attempt):
        """Имитирует один адресный отказ при сохранении результатов остальных операций."""
        from app.domain.models import VerificationError

        failures["unit"] = failures["unit"] or unit.id
        if failures["enabled"] and unit.id == failures["unit"]:
            raise VerificationError("timeout")
        return review(unit, old, new, attempt)

    reviewer.review = review_with_failure
    service.verifier = AIReviewCoordinator(reviewer, AILimits())
    extract = service.extractor.extract
    calls = []

    def uncertain_extract(*args, **kwargs):
        """Имитирует локальную неуверенность OCR одного абзаца настоящего PDF."""
        model = extract(*args, **kwargs)
        calls.append(model.name)
        for element in model.elements:
            if "Penalty" in element.text:
                element.words = [
                    replace(word, verified=False, confidence=0.4) for word in element.words
                ]
        return model

    service.extractor.extract = uncertain_extract
    page = browser_page
    page.goto(url)
    expect(page.locator("[data-ai-full]")).to_have_count(0)
    set_ai(page, targeted)
    for side, percent in [("old", "70"), ("new", "50")]:
        file = pdf(
            tmp_path / f"{side}.pdf",
            [f"2.2. Advance payment {percent}%.", f"5.2. Penalty {percent}%."],
        )
        page.locator(f"[data-upload={side}] [data-file-input]").set_input_files(str(file))
    with page.expect_response(
        lambda response: (
            response.url == url + "/api/v1/comparisons" and response.request.method == "POST"
        )
    ) as accepted:
        page.locator("[data-start]").click()
    job = accepted.value.json()
    assert (job["ai_full"], job["ai_unverified"]) == (False, targeted)
    expect(page.locator("[data-stage]")).to_have_text("Сравнение завершено.", timeout=60000)
    expect(page.locator("[data-confirmed-summary]")).to_have_text(
        "Найдено 1 подтверждённое различие."
    )
    expect(page.locator("[data-stat=total]")).to_have_text("1")
    page.get_by_text("Подробности проверки", exact=True).click()
    expect(page.locator("[data-warning-text]")).to_contain_text(
        "Некоторые фрагменты требуют визуальной проверки."
    )
    expect(page.locator("[data-list-count]")).to_have_text("1")
    page.locator("[data-filter-toggle]").click()
    if failure:
        retry = page.get_by_role("button", name="Продолжить проверку ИИ", exact=True)
        expect(retry).to_be_visible()
        expect(
            page.get_by_text("Продолжение ИИ-проверки необязательно", exact=True)
        ).to_be_visible()
        page.locator("[data-mark-difference]").first.check()
        expect(page.locator("[data-marked-count]")).to_have_text("1")
        calls_before_retry = len(calls)
        failures["enabled"] = False
        retry.click()
        expect(page.locator("[data-marked-count]")).to_have_text("0")
        expect(page.locator("[data-export-marked]")).to_be_disabled()
        expect(page.locator("[data-cancel]")).to_be_visible()
        expect(page.locator("[data-cancel]")).to_be_hidden(timeout=60000)
        expect(page.locator("[data-ai-retry]")).to_be_hidden()
        assert len(calls) == calls_before_retry
    expect(page.locator("[data-ai-retry-hint]")).to_be_hidden()
    if targeted:
        expect(page.locator("[data-ai-progress]")).to_be_hidden()
        operations = page.request.get(
            url + "/api/v1/comparisons/" + job["id"] + "/ai/operations"
        ).json()
        assert operations["items"] and all(
            unit["mode"] == "unverified" for unit in operations["items"]
        )
    before_calls = len(calls), len(reviewer.calls)
    page.locator("[data-show-unverified-toggle]").uncheck()
    expect(page.locator("[data-list-count]")).to_have_text("1")
    expect(page.locator("[data-warning-text]")).to_contain_text(
        "Некоторые фрагменты требуют визуальной проверки."
    )
    assert page.locator(".viewer__region--warning").count() == 0
    for side in ("old", "new"):
        link = page.locator(f"[data-viewer={side}] [data-export-pdf]")
        expect(link).to_have_attribute(
            "href", __import__("re").compile(r"show_unverified=false(?:&|$)")
        )
        with page.expect_download() as download:
            link.click()
        output = tmp_path / f"{side}-clean.pdf"
        download.value.save_as(str(output))
        colors = {
            tuple(float(n) for n in args)
            for args, operator in PdfReader(output).pages[0].get_contents().operations
            if operator in (b"RG", b"rg")
        }
        assert (0.85, 0.5, 0.05) not in colors
        assert (0.42, 0.46, 0.51) in colors
    page.locator("[data-show-unverified-toggle]").check()
    expect(page.locator("[data-list-count]")).to_have_text("2")
    assert (len(calls), len(reviewer.calls)) == before_calls


@pytest.mark.real
def test_real_contracts_matrix_and_visual_exports(live_server, browser_page, tmp_path):
    """Проверяет исходные договоры через UI и независимую матрицу, не публикуя их в Git."""
    from playwright.sync_api import expect

    originals = ROOT / "examples"
    old = next(originals.glob("Договор_поставки*.docx"), None)
    new = next(originals.glob("Договор_поставки*.pdf"), None)
    if old is None or new is None:
        pytest.skip("Локальные реальные договоры отсутствуют")
    hashes = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in (old, new)}
    page = browser_page
    url, service = live_server
    page.goto(url)
    page.locator("[data-upload=old] [data-file-input]").set_input_files(str(old))
    page.locator("[data-upload=new] [data-file-input]").set_input_files(str(new))
    with page.expect_response(
        lambda response: (
            response.url == url + "/api/v1/comparisons" and response.request.method == "POST"
        )
    ) as accepted:
        page.locator("[data-start]").click()
    job = accepted.value.json()
    expect(page.locator("[data-stage]")).to_contain_text(
        __import__("re").compile("Сравнение завершено|Фрагменты не удалось проверить"),
        timeout=240000,
    )
    result = service.storage.read_result(job["id"])
    assert page.locator(".viewer__region--warning").count() == 0
    page.locator("[data-filter-toggle]").click()
    # Геометрия части банковских реквизитов остаётся непроверенной: явно
    # показываем эти записи, не меняя их статуса ради эталонной проверки.
    page.locator("[data-show-unverified-toggle]").check()
    page.locator("[data-filter-all]").click()
    matrix = json.loads((originals / "golden-matrix.json").read_text(encoding="utf-8"))
    validation = validate_matrix(matrix, result)
    output = ROOT / ".cache/real-verified"
    output.mkdir(parents=True, exist_ok=True)
    (output / "result.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (output / "validation.json").write_text(
        json.dumps({"hashes": hashes, **validation}, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    page.locator(".review-details > summary").click()
    matrix_entries = {entry["id"]: entry for entry in matrix["entries"]}
    for entry_id, filename in (
        ("SEED-001", "advance"),
        ("SEED-002", "penalty"),
        ("SEED-004", "account"),
    ):
        entry = matrix_entries[entry_id]
        section, old_value, new_value = entry["old_section"], entry["old_text"], entry["new_text"]
        difference = next(
            d
            for d in result["differences"]
            if d["old_section"] == section
            and d["old_text"] == old_value
            and d["new_text"].replace(" ", "") == new_value
        )
        from app.application.review import review_list

        visible = review_list(result, show_unverified=True)["items"]
        index = next(i for i, d in enumerate(visible) if difference["id"] in d["member_ids"])
        page.locator(f'[data-index="{index}"]').click()
        expect(page.locator("[data-detail-old]")).to_have_text(old_value)
        for image in page.locator("[data-page-image]").all():
            image.evaluate("image => image.decode()")
        page.wait_for_function("""() => [...document.querySelectorAll('[data-viewer]')].every(panel => {
            const viewport = panel.querySelector('[data-viewport]').getBoundingClientRect();
            const selected = panel.querySelector('.viewer__region--selected')?.getBoundingClientRect();
            return selected && selected.top >= viewport.top && selected.bottom <= viewport.bottom;
        })""")
        page.screenshot(path=str(output / f"ui-{filename}.png"), full_page=True)
    for side in ("old", "new"):
        with page.expect_download() as download:
            page.locator(f"[data-viewer={side}] [data-export-pdf]").click()
        download.value.save_as(str(output / f"{side}-highlighted.pdf"))
    assert {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in (old, new)} == hashes
    assert validation["failed"] == 0, validation


def test_multiple_filters_report_and_missing_side_navigation(live_server, browser_page, tmp_path):
    """Фильтры, сброс, PDF-отчёт и оба направления переходов учитывают пагинацию 6/4 и выключатель связи."""
    from playwright.sync_api import expect

    from app.domain.models import Page
    from tests.factories import version
    from tests.fakes import FakeExtractor

    old = version(
        [
            "8.1. Предыдущий длинный неизменный пункт договора.",
            "8.2. Подрядчик возмещает расходы при отмене заказа.",
            "8.3. Следующий длинный неизменный пункт договора.",
            "9.1. Аванс 50%.",
        ],
        "pdf",
    )
    new = version(
        [
            old.elements[0].text,
            "8.4. Покупатель самостоятельно организует перевозку продукции.",
            old.elements[2].text,
            "9.1. Аванс 70%.",
        ],
        "pdf",
    )
    for doc, count in ((old, 6), (new, 4)):
        doc.pages = [Page(i, 600, 850, "text", 1.0) for i in range(1, count + 1)]
        for element in doc.elements:
            element.words = [
                replace(w, region=replace(w.region, page=count)) for w in element.words
            ]
        doc.pdf = str(pdf(tmp_path / f"model-{count}.pdf", ["Navigation test"], pages=count))
    url, service = live_server
    service.extractor = FakeExtractor(old, new)
    page = browser_page
    page.goto(url)
    for side, doc in (("old", old), ("new", new)):
        page.locator(f"[data-upload={side}] [data-file-input]").set_input_files(doc.pdf)
    page.locator("[data-start]").click()
    expect(page.locator("[data-stage]")).to_contain_text(
        __import__("re").compile("Сравнение завершено|Фрагменты не удалось проверить"),
        timeout=60000,
    )
    page.get_by_role("button", name="Фильтры", exact=True).click()
    choose_categories(page, "text_deleted", "number_modified")
    expect(page.locator("[data-list-count]")).to_have_text("2")
    page.locator("[data-differences] button").filter(has_text="удалён фрагмент").click()
    expect(page.locator("[data-viewer=old] [data-page-number]")).to_have_value("6")
    expect(page.locator("[data-viewer=new] [data-page-number]")).to_have_value("4")
    report = page.locator("[data-export-report]")
    screenshots = Path(".cache/screenshots")
    screenshots.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(screenshots / "multiple-filters.png"), full_page=True)
    assert parse_qs(urlsplit(report.get_attribute("href")).query)["category"] == [
        "number_modified",
        "text_deleted",
    ]
    with page.expect_download() as download:
        report.click()
    file = tmp_path / "filtered-report.pdf"
    download.value.save_as(file)
    text = "".join(p.extract_text() for p in PdfReader(file).pages)
    assert "возмещает" in text and "самостоятельно" not in text
    page.locator("[data-sync]").click()
    control = page.locator("[data-viewer=new] [data-page-number]")
    control.fill("1")
    control.press("Enter")
    expect(control).to_have_value("1")
    page.locator("[data-differences] button").filter(has_text="удалён фрагмент").click()
    expect(control).to_have_value("1")
    page.locator("[data-sync]").click()
    page.locator("[data-filter-reset]").click()
    expect(page.locator("[data-list-count]")).to_have_text("3")
    page.locator("[data-differences] button").filter(has_text="добавлен фрагмент").click()
    expect(control).to_have_value("4")
    expect(page.locator("[data-viewer=old] [data-page-number]")).to_have_value("6")


@pytest.mark.real
def test_real_six_to_four_pages_selection_and_filters(live_server, browser_page, tmp_path):
    """Новая приватная пара проходит реальный worker и показывает связанный переход 6 → 4."""
    from playwright.sync_api import expect

    files = [ROOT / "examples" / name for name in ("old.docx", "new.pdf")]
    if not all(p.is_file() for p in files):
        pytest.skip("Приватная пара 6/4 страницы отсутствует")
    page = browser_page
    page.goto(live_server[0])
    for side, path in zip(("old", "new"), files, strict=True):
        page.locator(f"[data-upload={side}] [data-file-input]").set_input_files(str(path))
    page.locator("[data-start]").click()
    expect(page.locator("[data-stage]")).to_contain_text(
        __import__("re").compile("Сравнение завершено|Фрагменты не удалось проверить"),
        timeout=180000,
    )
    expect(page.locator("[data-viewer=old] [data-page-count]")).to_have_text("/ 6")
    expect(page.locator("[data-viewer=new] [data-page-count]")).to_have_text("/ 4")
    expect(page.locator("[data-viewer=old] [data-export-word]")).to_be_visible()
    expect(page.locator("[data-viewer=new] [data-export-word]")).to_be_hidden()
    page.locator("[data-filter-toggle]").click()
    choose_categories(page, "text_added")
    page.locator("[data-differences] button").filter(has_text="Пункт 6.3 —").first.click()
    expect(page.locator("[data-viewer=old] [data-page-number]")).to_have_value("4")
    expect(page.locator("[data-viewer=new] [data-page-number]")).to_have_value("3")
    expect(page.locator("[data-viewer=old] .viewer__region--selected")).to_have_count(0)
    choose_categories(page, "text_deleted")
    page.locator("[data-differences] button").filter(has_text="Пункт 8.5 —").first.click()
    expect(page.locator("[data-viewer=old] [data-page-number]")).to_have_value("6")
    expect(page.locator("[data-viewer=new] [data-page-number]")).to_have_value("4")
    page.locator("[data-show-unverified-toggle]").uncheck()
    with page.expect_download() as download:
        page.locator("[data-export-report]").click()
    report = tmp_path / "real-filtered-report.pdf"
    download.value.save_as(report)
    text = "".join(p.extract_text() for p in PdfReader(report).pages)
    assert "возвратить" in text
    output = ROOT / ".cache/advertising-verified"
    output.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(output / "ui-6-to-4.png"), full_page=True)


@pytest.mark.parametrize("category", ["text_added", "text_deleted"])
def test_both_viewers_navigate_while_selected_image_is_pending(
    live_server, browser_page, tmp_path, category
):
    """Ожидание растра выбранной стороны не блокирует /correspondence и вторую панель."""
    from playwright.sync_api import expect

    from app.domain.models import Page
    from tests.factories import docx, version
    from tests.fakes import FakeExtractor

    old = version(
        [
            "8.1. Предыдущий неизменный пункт договора.",
            "8.2. Подрядчик возмещает расходы при отмене заказа.",
            "8.3. Следующий неизменный пункт договора.",
        ],
        "docx",
    )
    new = version(
        [
            old.elements[0].text,
            "8.4. Покупатель самостоятельно организует перевозку продукции.",
            old.elements[2].text,
        ],
        "pdf",
    )
    for document, count in ((old, 6), (new, 4)):
        document.pages = [Page(i, 600, 850, "text", 1) for i in range(1, count + 1)]
        for element in document.elements:
            element.words = [
                replace(w, region=replace(w.region, page=count)) for w in element.words
            ]
        document.pdf = str(pdf(tmp_path / f"preview-{count}.pdf", ["Navigation"], pages=count))
    url, service = live_server
    service.extractor = FakeExtractor(old, new)
    page = browser_page
    page.goto(url)
    upload_old = docx(tmp_path / "our.docx", ["Navigation"])
    page.locator("[data-upload=old] [data-file-input]").set_input_files(str(upload_old))
    page.locator("[data-upload=new] [data-file-input]").set_input_files(new.pdf)
    page.locator("[data-start]").click()
    expect(page.locator("[data-stage]")).to_contain_text(
        __import__("re").compile("Сравнение завершено|Фрагменты не удалось проверить"),
        timeout=60000,
    )
    page.locator("[data-filter-toggle]").click()
    choose_categories(page, category)
    expect(page.locator("[data-list-count]")).to_have_text("1")
    page.locator("[data-sync]").click()
    for side in ("old", "new"):
        control = page.locator(f"[data-viewer={side}] [data-page-number]")
        control.fill("1")
        control.press("Enter")
        expect(control).to_have_value("1")
    page.locator("[data-sync]").click()
    side = "new" if category == "text_added" else "old"
    count = 4 if side == "new" else 6
    held = []
    page.route(f"**/pages/{side}/{count}?*", lambda route: held.append(route))
    try:
        with page.expect_request(
            lambda request: "/correspondence/" in request.url and "difference_id=" in request.url
        ):
            page.locator("[data-differences] [data-index]").click()
        expect(page.locator("[data-viewer=old] [data-page-number]")).to_have_value("6")
        expect(page.locator("[data-viewer=new] [data-page-number]")).to_have_value("4")
        assert held
        page.wait_for_function(
            "side => !document.querySelector(`[data-viewer=${side}] [data-page-image]`).complete",
            arg=side,
        )
    finally:
        for route in held:
            route.continue_()
        page.unroute(f"**/pages/{side}/{count}?*")
    page.locator("[data-sync]").click()
    missing = "old" if side == "new" else "new"
    control = page.locator(f"[data-viewer={missing}] [data-page-number]")
    control.fill("1")
    control.press("Enter")
    page.locator("[data-differences] [data-index]").click()
    expect(control).to_have_value("1")


@pytest.mark.real
def test_excel_workbooks(live_server, browser_page, tmp_path):
    """Проверяет настоящий просмотр до отправки и скачивание результата двух книг."""
    from openpyxl import load_workbook
    from playwright.sync_api import expect

    from tests.integration.test_excel import OUT, ROUTE, SAMPLES

    page = browser_page
    page.set_viewport_size({"width": 1640, "height": 964})
    errors = []
    posts = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("request", lambda r: posts.append(r.url) if r.method == "POST" else None)
    page.goto(live_server[0])
    OUT.mkdir(exist_ok=True, parents=True)
    loc = page.locator
    page.screenshot(path=str(OUT / "01-before.png"), full_page=True)
    old = loc("[data-upload=old] input")
    new = loc("[data-upload=new] input")
    old.set_input_files(str(SAMPLES / "prev.xlsx"))
    new.set_input_files(str(pdf(tmp_path / "initial.pdf", ["Document"])))
    expect(loc("[data-start]")).to_be_disabled()
    expect(loc("[data-stage]")).to_contain_text("два файла XLSX")
    new.set_input_files(str(SAMPLES / "after.xlsx"))
    expect(loc(".book__image")).to_have_count(2, timeout=20000)
    expect(loc("[data-book=old] [data-tabs] button")).to_have_count(26)
    expect(loc("[data-book=old] [data-cell]").first).to_be_visible()
    page.screenshot(path=str(OUT / "02-loaded.png"), full_page=True)
    assert not posts
    with page.expect_response(lambda r: r.url.endswith(ROUTE) and r.status == 202) as pending:
        loc("[data-start]").click()
    assert pending.value.json()["comparison_type"] == "spreadsheet"
    expect(loc("[data-book-report]")).to_have_attribute(
        "href", re.compile("/report$"), timeout=60000
    )
    loc("[data-book-sheet]").select_option(index=2)
    loc("[data-book-kind]").select_option("changed")
    entry = loc("[data-book-items] button").filter(has_text="C188 → C195")
    entry.click()
    expect(loc("[data-book-position]")).to_have_text("3 из 8")
    a = loc("[data-book=old] [data-cell=C188]")
    b = loc("[data-book=new] [data-cell=C195]")
    expect(a).to_have_class(re.compile("is-active"))
    expect(b).to_have_class(re.compile("is-active"))
    expect(a).to_have_text("Да")
    expect(b).to_have_text("Нет")
    assert abs(a.bounding_box()["y"] - b.bounding_box()["y"]) < 3
    page.screenshot(path=str(OUT / "03-result.png"), full_page=True)
    loc("[data-book-next]").click()
    expect(loc("[data-book=old] [data-address]")).to_have_text("C189")
    loc("[data-book-sync]").click()
    loc("[data-book=new] [data-sheet-picker]").select_option(index=0)
    expect(loc("[data-book=old] [data-sheet-picker]")).to_have_value("s2")
    loc("[data-book-sync]").click()
    expect(loc("[data-book=new] [data-sheet-picker]")).to_have_value("s2")
    loc("[data-book=old] [data-more]").click()
    expect(loc("[data-book=old] [data-scale]")).to_have_value("125")
    loc("[data-book-query]").fill("C188")
    expect(loc("[data-book-position]")).to_have_text("1 из 1")
    for key, filename in (("book-report", "browser.pdf"), ("notes", "browser.xlsx")):
        with page.expect_download() as downloaded:
            loc(f"[data-{key}]").click()
        downloaded.value.save_as(OUT / filename)
    assert (OUT / "browser.pdf").read_bytes().startswith(b"%PDF")
    assert load_workbook(OUT / "browser.xlsx").worksheets[1]["C195"].comment
    page.set_viewport_size({"width": 390, "height": 844})
    page.screenshot(path=str(OUT / "narrow.png"), full_page=True)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    loc("[data-reset]").click()
    expect(loc("[data-books]")).to_be_hidden()
    assert len(posts) == 1
    assert not errors, errors


def test_excel_read_only_link_and_switch(live_server, browser_page, tmp_path):
    """Проверяет реальную загрузку, смену режима и чтение через одноразовую ссылку."""
    from playwright.sync_api import expect

    from tests.integration.test_excel import generate

    base, service = live_server
    page = browser_page
    paths, _ = generate(55, tmp_path)
    page.goto(base)
    set_ai(page, False)
    for side, path in zip(("old", "new"), paths, strict=True):
        page.locator(f"[data-upload={side}] input").set_input_files(str(path))
    expect(page.locator("[data-book=old] [data-tabs] button")).to_have_count(1)
    expect(page.locator("[data-books]")).to_be_visible()
    for side in ("old", "new"):
        path = pdf(tmp_path / f"again{side}.pdf", ["PDF"])
        page.locator(f"[data-upload={side}] input").set_input_files(str(path))
    expect(page.locator("[data-books]")).to_be_hidden()
    expect(page.locator("[data-ai-unverified]")).not_to_be_checked()
    expect(page.locator("[data-start]")).to_be_enabled()
    with paths[0].open("rb") as a, paths[1].open("rb") as b:
        job = service.submit(
            "",
            "a.xlsx",
            a,
            "b.xlsx",
            b,
            True,
            integration_client="books",
            idempotency_key="test-key",
        )
    end = time.monotonic() + 30
    while service.repository.get(job.id).status != "completed" and time.monotonic() < end:
        time.sleep(0.1)
    link = service.access_link(job.id, "books", base, 60)
    page.goto(link["url"])
    expect(page.locator("[data-book-report]")).to_have_attribute(
        "href", re.compile("/report$"), timeout=20000
    )
    expect(page.locator("[data-notes]")).to_have_attribute("href", re.compile("xlsx$"))
    expect(page.locator("[data-delete]")).to_be_hidden()
    expect(page.locator("[data-start]")).to_be_hidden()
    assert "ticket" not in page.url
    page.reload()
    expect(page.locator("[data-book-items] button").first).to_be_visible()
    page.locator("[data-book=old] [data-find]").click()
    page.locator("[data-book=old] .book__search input").fill("SKU")
    page.locator("[data-book=old] .book__search button").click()
    expect(page.locator("[data-book=old] .book__search small")).to_contain_text("1 из")
    with page.expect_download() as downloaded:
        page.locator("[data-notes]").click()
    assert downloaded.value.suggested_filename.endswith(".xlsx")


def test_excel_large_preview(live_server, browser_page, tmp_path):
    """Проверяет лимит пикселей локального просмотра без блокировки отправки пары."""
    from openpyxl import Workbook
    from openpyxl.drawing.image import Image as Drawing
    from PIL import Image
    from playwright.sync_api import expect

    icon = tmp_path / "icon.png"
    Image.new("RGB", (1600, 1300)).save(icon)
    book = Workbook()
    for i in range(24):
        book.active.add_image(Drawing(icon), f"A{i + 1}")
    path = tmp_path / "graphics.xlsx"
    book.save(path)
    page = browser_page
    page.goto(live_server[0])
    for side in ("old", "new"):
        page.locator(f"[data-upload={side}] input").set_input_files(str(path))
    expect(page.locator("[data-book=old] .book__notice")).to_contain_text("Предпросмотр недоступен")
    expect(page.locator("[data-start]")).to_be_enabled()
    expect(page.locator(".book__image")).to_have_count(0)
