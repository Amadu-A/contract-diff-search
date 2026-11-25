# tests/integration/test_review_extraction.py
"""Проверка логических строк поверх настоящего извлечения PDF, включая OCR."""

from dataclasses import asdict

import pytest
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

from app.application.review import review_rows
from app.domain.comparison import compare
from app.infrastructure.ocr import TesseractOCR
from app.infrastructure.pdf import PdfDocumentExtractor, render_page
from app.infrastructure.word import LibreOffice
from tests.factories import pdf, version


def test_deadline_is_one_row_using_real_comparison():
    """Настоящий локальный diff объединяет число и тип дней, сохраняя исходные атомы."""
    result = compare(
        version(["4.2. Срок оплаты: 5 рабочих дней."]),
        version(["4.2. Срок оплаты: 30 календарных дней."]),
    )
    rows = review_rows(asdict(result))
    assert len(rows) == 1
    assert rows[0]["old_text"] == "5 рабочих дней"
    assert rows[0]["new_text"] == "30 календарных дней"
    assert set(rows[0]["member_ids"]) == {item.id for item in result.differences}


@pytest.mark.parametrize("scanned", [False, True])
def test_explicit_signature_fields_survive_native_and_ocr(settings, tmp_path, scanned):
    """Текстовые сведения подписи сохраняются отдельно; OCR не становится проверкой сертификата."""
    extractor = PdfDocumentExtractor(settings, TesseractOCR(settings), LibreOffice(settings))
    documents = []
    for side, serial, date, clock in (
        ("old", "1111111111111111", "19.11.2026", "10:40"),
        ("new", "2222222222222222", "23.11.2026", "11:12"),
    ):
        source = pdf(
            tmp_path / f"{side}.pdf",
            [
                "4.2. Срок оплаты: 30 календарных дней.",
                f"Серийный номер сертификата: {serial}",
                f"Дата подписания: {date}",
                f"Время подписания: {clock}",
                "ИНН 1234567890",
            ],
        )
        if scanned:
            image = render_page(source, 1, 3)
            target = tmp_path / f"{side}-scan.pdf"
            drawing = canvas.Canvas(str(target), pagesize=(595, 842))
            drawing.drawImage(ImageReader(image), 0, 0, 595, 842)
            drawing.save()
            image.close()
            source = target
        documents.append(
            extractor.extract(source, source.name, tmp_path / side, False, lambda _: None)
        )
    result = compare(*documents)
    rows = review_rows(asdict(result))
    signatures = [row for row in rows if row["bucket"] == "signatures"]
    assert len(signatures) == 1
    assert len(signatures[0]["members"]) >= 3
    assert "1111111111111111" in signatures[0]["old_text"]
    assert "2222222222222222" in signatures[0]["new_text"]
    assert "ИНН" not in signatures[0]["old_text"] + signatures[0]["new_text"]
    assert not any(document.signed for document in documents)
