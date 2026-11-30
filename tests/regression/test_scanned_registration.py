# tests/regression/test_scanned_registration.py
"""Независимые проверки совмещения сканов и сохранения содержательных правок."""

from copy import deepcopy
from dataclasses import asdict, replace

import numpy as np
import pytest
from PIL import Image, ImageDraw, ImageFont

from app.application.ai_planning import expand_context, unverified_plan
from app.application.ai_review import AILimits, AIReviewCoordinator
from app.application.queries import correspondence, page_regions
from app.application.review import filter_rows, review_rows, review_statistics
from app.domain.comparison import compare
from app.domain.matching import project_region
from app.domain.models import (
    AIModes,
    AIObservation,
    AIReply,
    Difference,
    ElementMatch,
    GraphicElement,
    Page,
    PageAlignment,
    VisualRegion,
)
from app.domain.visibility import visible
from app.infrastructure.graphics import printed_image
from app.infrastructure.pdf import _elements_from_pages, _ocr_layout
from app.infrastructure.visual_compare import ImageComparer, _same_ink
from tests.factories import font, pdf, version


def test_projection_round_trip_and_unmapped_page():
    """Изменённая пагинация не подменяется равенством номеров страниц."""
    alignment = PageAlignment(2, 5, (1.02, 0, 8, 0, 1.02, -4), 100, 0.9, 0.3)
    area = VisualRegion(2, 50, 80, 150, 110)
    mapped = project_region(area, [alignment])
    assert mapped.page == 5
    back = project_region(mapped, [alignment], True)
    assert tuple(vars(back).values()) == pytest.approx(tuple(vars(area).values()))
    assert project_region(VisualRegion(1, 0, 0, 10, 10), [alignment]) is None


@pytest.mark.parametrize("grouped", [False, True])
def test_local_proofs_from_other_sections_cannot_hide_actual_replacement(grouped):
    """«Цена» и «Штраф» в соседних пунктах не являются доказательством совпадения изменённой пары."""
    old = version(["1.1. Цена договора", "2.1. Штраф договора"], "pdf")
    new = version(["1.1. Штраф договора", "2.1. Цена договора"], "pdf")
    for a, b in ((old.elements[0], new.elements[1]), (old.elements[1], new.elements[0])):
        new.visual_matches.append(
            ElementMatch(
                [e.id for e in old.elements] if grouped else [a.id],
                [e.id for e in new.elements] if grouped else [b.id],
                "image_word_same",
                0.99,
                old_regions=[a.words[1].region],
                new_regions=[b.words[1].region],
            )
        )
    compared = compare(old, new)
    changes = [d for d in compared.differences if d.active and d.category == "text_modified"]
    assert {d.old_section for d in changes} == {"1.1", "2.1"}


def test_local_pair_proof_still_resolves_actual_ocr_alias():
    """Прямая пара изображений снимает ложное OCR-различие, сохраняя покрытие."""
    old = version(["1.2. Договор ОКС действует без изменений"], "pdf")
    new = version(["1.2. Договор OKC действует без изменений"], "pdf")
    old.pages[0].mode = new.pages[0].mode = "scanned"
    a, b = old.elements[0], new.elements[0]
    new.visual_matches = [
        ElementMatch(
            [a.id],
            [b.id],
            "image_word_same",
            0.99,
            old_regions=[a.words[2].region],
            new_regions=[b.words[2].region],
        )
    ]
    result = compare(old, new)
    assert not any(d.active for d in result.differences)
    assert result.coverage.old[a.id] == result.coverage.new[b.id] == "unchanged"


def test_visual_word_proof_cannot_verify_hidden_word_fields():
    """Равенство растра не подтверждает скрытое свойство Word, недоступное в PDF."""
    old = version(["1.2. Одинаковый видимый текст договора"], "docx")
    new = version(["1.2. Одинаковый видимый текст договора"], "pdf")
    old.pages[0].mode = new.pages[0].mode = "scanned"
    a, b = old.elements[0], new.elements[0]
    a.attributes["hidden_fields"] = "MERGEFIELD hidden_value"
    new.visual_matches = [
        ElementMatch(
            [a.id],
            [b.id],
            "image_word_same",
            0.99,
            old_regions=[w.region for w in a.words],
            new_regions=[w.region for w in b.words],
        )
    ]
    result = compare(old, new)
    unsupported = [d for d in result.differences if d.unverified_reason == "unsupported_property"]
    assert unsupported and all(d.active for d in unsupported)


@pytest.mark.parametrize("size", [14, 25])
@pytest.mark.parametrize(
    "before,after",
    [
        ("70%", "50%"),
        ("не обязан", "обязан"),
        ("30 дней", "90 дней"),
        ("40817810000000001234", "40817810000000001284"),
    ],
)
def test_local_ink_never_uses_page_similarity_to_hide_content(before, after, size):
    """Один знак на почти одинаковом белом фоне остаётся различием."""
    font()
    from reportlab.pdfbase import pdfmetrics

    path = pdfmetrics.getFont("TestCyrillic").face.filename
    images = []
    for text in (before, after):
        image = Image.new("L", (900, 70), 255)
        ImageDraw.Draw(image).text((10, 10), text, font=ImageFont.truetype(path, size), fill=0)
        images.append(np.asarray(image))
    assert not _same_ink(*images)
    assert _same_ink(images[0], images[0])


def test_ocr_copy_does_not_destroy_original_or_black_print():
    """Синие штрихи убираются из печатной копии, исходный растр сохраняется."""
    original = Image.new("RGB", (120, 60), "white")
    draw = ImageDraw.Draw(original)
    draw.rectangle((5, 5, 40, 20), fill="black")
    draw.line((60, 5, 100, 40), fill=(20, 40, 180), width=4)
    snapshot = original.tobytes()
    with printed_image(original) as clean:
        assert clean.getpixel((10, 10)) == (0, 0, 0)
        assert clean.getpixel((60, 5)) == (255, 255, 255)
    assert original.tobytes() == snapshot


@pytest.mark.parametrize("separator", [":", ""])
def test_ocr_columns_and_footer_preserve_party_and_clause_boundary(separator):
    """Перемешанные блоки OCR не склеивают счета сторон и визу с пунктом договора."""
    words = []
    for text, x, y in (
        ("7.3.", 40, 100),
        ("Одинаковый", 80, 100),
        ("пункт", 150, 100),
        ("ПОСТАВЩИК" + separator, 40, 400),
        ("ПОКУПАТЕЛЬ" + separator, 330, 400),
        ("ИНН", 40, 430),
        ("1111111111", 80, 430),
        ("ИНН", 330, 430),
        ("2222222222", 370, 430),
        ("ВИЗА", 40, 780),
        ("ПОСТАВЩИКА", 90, 780),
    ):
        words.append(
            dict(
                text=text,
                box=(x, y, x + len(text) * 5, y + 10),
                confidence=0.99,
                verified=True,
                paragraph=0,
            )
        )
    ordered = _ocr_layout(list(reversed(words)), 600, 850)
    elements = _elements_from_pages([(Page(1, 600, 850, "scanned", 0.99), ordered)])
    assert next(e for e in elements if e.section == "7.3").text == "7.3. Одинаковый пункт"
    supplier = next(e for e in elements if "1111111111" in e.text)
    buyer = next(e for e in elements if "2222222222" in e.text)
    assert supplier.attributes["party"] == "поставщик"
    assert buyer.attributes["party"] == "покупатель"
    assert "2222222222" not in supplier.text
    assert any(e.kind == "furniture" and "ВИЗА" in e.text for e in elements)


def registered_result():
    """Задаёт разную пагинацию и непроверенную содержательную рукопись."""
    old = version(["Другая страница", "Покупатель: адрес старый"], "pdf")
    new = version(["Промежуточный текст", "Другая страница", "Покупатель: адрес новый"], "pdf")
    new.page_alignments = [PageAlignment(2, 3, (1, 0, 12, 0, 1, 0), 100, 0.9, 0.3)]
    result = compare(old, new)
    result.differences = [
        Difference(
            "note",
            "unverified_region",
            "Новая рукописная отметка — важно проверить",
            new_text="Содержательная рукописная отметка",
            new_regions=[VisualRegion(3, 60, 200, 230, 260)],
            new_element="G3-1",
            status="unverified",
            subcategories=["handwritten_content"],
            unverified_reason="unreadable_image",
        )
    ]
    return result


def test_targeted_images_use_registered_region_and_text_inside_crop():
    """Рукопись на третьей странице сравнивается со второй, без чужого OCR и циклов."""
    result = registered_result()
    (unit,) = unverified_plan(result, 3600)
    assert unit.kind == "handwritten_content"
    assert unit.targets == ["note"]
    assert [r.page for r in unit.old_regions] == [2]
    assert [r.page for r in unit.new_regions] == [3]
    assert "Другая страница" not in unit.old_text
    assert "Промежуточный" not in unit.new_text
    assert expand_context(result, unit, 3600)
    assert not expand_context(result, unit, 3600)
    assert unit.old_regions[0].page == 2


def test_added_handwritten_note_uses_registered_page_without_fake_highlight():
    """Отсутствующая старая рукопись получает соответствующую страницу, без вымышленных координат."""
    result = registered_result()
    response = correspondence(asdict(result), "new", 3, "note")
    assert response == {"page": 2, "method": "image_registration"}
    assert not result.differences[0].old_regions


@pytest.mark.parametrize("operation", ["added", "modified", "deleted"])
def test_handwritten_content_is_never_confirmed_by_graphic_confidence(operation):
    """Добавление, изменение и исчезновение рукописи требуют транскрипции и остаются важными."""
    result = registered_result()
    old_note = GraphicElement(
        "G2-note",
        VisualRegion(2, 50, 200, 230, 260),
        "old",
        "ff",
        "unused",
        "Рукописная оговорка",
        0.95,
        "handwritten_content",
    )
    new_note = GraphicElement(
        "G3-note",
        VisualRegion(3, 62, 200, 242, 260),
        "new",
        "fe",
        "unused",
        "Рукописная оговорка",
        0.95,
        "handwritten_content",
        True,
    )
    result.old.graphics = [] if operation == "added" else [old_note]
    result.new.graphics = [] if operation == "deleted" else [new_note]
    compared = compare(result.old, result.new)
    notes = [d for d in compared.differences if "handwritten_content" in d.subcategories]
    assert len(notes) == 1
    assert notes[0].status == "unverified" and visible(notes[0], False)
    units = [u for u in unverified_plan(compared, 3600) if u.kind == "handwritten_content"]
    assert len(units) == 1
    assert units[0].old_regions[0].page == 2
    assert units[0].new_regions[0].page == 3


def test_same_looking_signature_on_wrong_page_is_not_selected():
    """Повторяющийся pHash не переносит визу из другой страницы вместо соответствующей области."""
    result = registered_result()
    result.old.graphics = [
        GraphicElement("G2-0", VisualRegion(2, 50, 760, 180, 820), "old", "ff", "unused")
    ]
    result.new.graphics = [
        GraphicElement("G1-0", VisualRegion(1, 50, 760, 180, 820), "old", "ff", "unused"),
        GraphicElement("G3-0", VisualRegion(3, 62, 760, 192, 820), "rescan", "fe", "unused"),
    ]
    compared = compare(result.old, result.new)
    target = next(d for d in compared.differences if d.old_element == "G2-0")
    assert target.new_element == "G3-0"
    assert target.status == "unverified"
    assert not any(d.category == "graphic_moved" for d in compared.differences)


def test_repeated_ocr_disagreement_does_not_claim_registered_print_was_verified(
    settings, monkeypatch
):
    """Согласие двух OCR-проходов одного скана не закрывает визуальную неопределённость."""
    from app.infrastructure.ocr import TesseractOCR
    from app.infrastructure.pdf import PdfDocumentExtractor
    from app.infrastructure.word import LibreOffice

    old = version(["1. Покупатель не обязан"], "pdf")
    new = version(["1. Покупатель т обязан"], "pdf")
    old.pages[0].mode = new.pages[0].mode = "scanned"
    new.page_alignments = [PageAlignment(1, 1, (1, 0, 0, 0, 1, 0), 100, 0.99, 0)]
    result = compare(old, new)
    extractor = PdfDocumentExtractor(settings, TesseractOCR(settings), LibreOffice(settings))
    monkeypatch.setattr(
        extractor,
        "_fragment_reading",
        lambda document, element, span, value, *args: (value, 0.99, ""),
    )
    extractor.recheck(result, lambda _: None)
    active = [d for d in result.differences if d.active]
    assert active and all(d.status == "unverified" for d in active)
    assert all(d.verified_by != "ocr_recheck" for d in active)
    assert result.coverage.resolved_algorithms == 0


def test_unconfirmed_targeted_hypothesis_does_not_multiply_user_rows():
    """Неподтверждённый ответ остаётся в диагностике исходной неопределённости."""
    result = registered_result()

    class Reviewer:
        """Возвращает только недоказанную догадку, без новых пользовательских фактов."""

        def review(self, unit, old, new, attempt):
            """Сохраняет первоначальную неопределённость."""
            return AIReply(
                "uncertain",
                False,
                [AIObservation("text_added", new_value="Непроверенная догадка", new_ref="n0")],
                complete=False,
            )

    AIReviewCoordinator(Reviewer(), AILimits(retries=0)).verify(
        result, lambda stage: None, modes=AIModes(unverified=True)
    )
    assert len(result.differences) == 1
    assert result.differences[0].active
    assert result.ai_review.units[0].observations


def test_important_note_survives_hidden_unverified_without_confirmation():
    """Список, маркеры и отчёт сохраняют важное предупреждение, счётчик фактов честный."""
    result = registered_result()
    result.differences.append(
        Difference("ordinary", "unverified_region", "Обычный OCR", status="unverified")
    )
    data = asdict(result)
    rows = filter_rows(review_rows(data), buckets=["content", "signatures"], show_unverified=False)
    assert len(rows) == 1 and rows[0]["important"]
    assert rows[0]["status"] == "unverified"
    assert review_statistics(rows)["total"] == 0
    assert visible(result.differences[0], False)
    assert not visible(result.differences[1], False)
    assert page_regions(data, "new", 3, False)["items"][0]["subcategories"] == [
        "handwritten_content"
    ]


def test_printed_field_can_match_under_independent_added_signature():
    """Новая графика не блокирует доказанное совпадение печатного поля и остаётся отдельным фактом."""
    from app.application.ai_evidence import merge_reply

    result = registered_result()
    a, b = result.old.elements[1], result.new.elements[2]
    result.differences = [
        Difference(
            "print",
            "text_modified",
            "Поле",
            "адрсс",
            "адрес",
            old_element=a.id,
            new_element=b.id,
            old_regions=[a.words[1].region],
            new_regions=[b.words[1].region],
            status="unverified",
        ),
        Difference("signature", "graphic_added", "Новая подпись", new_regions=[b.words[1].region]),
    ]
    (unit,) = unverified_plan(result, 3600)
    assert unit.printed_only
    observation = AIObservation(
        "unchanged",
        old_value="Печатное поле одинаково",
        new_value="Печатное поле одинаково",
        old_ref="o0",
        new_ref="n0",
        confidence=0.99,
        mapping_confirmed=True,
        mapping_reason="Та же сторона договора и поле",
        covers_region=True,
    )
    merge_reply(
        result, unit, AIReply("same", True, evidence=[observation], visual_refs=["o0", "n0"])
    )
    assert not result.differences[0].active
    assert result.differences[1].active
    assert result.ai_review.resolutions["print"] == "same"


def test_registration_finds_transformed_page_after_inserted_cover(tmp_path, settings):
    """Реальный растр с поворотом и масштабом находится после вставки, исходные координаты не меняются."""
    import hashlib

    import cv2
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen import canvas

    from app.infrastructure.ocr import TesseractOCR
    from app.infrastructure.pdf import PdfDocumentExtractor, render_page
    from app.infrastructure.word import LibreOffice

    source = pdf(
        tmp_path / "source.pdf",
        [
            f"{i}. Отгрузка {hashlib.sha256(str(i).encode()).hexdigest()[:24]} и оплата товара."
            for i in range(1, 23)
        ],
    )
    # Устойчивые визуальные ориентиры в полях не зависят от Arial/DejaVu в ОС.
    import random

    drawing = canvas.Canvas(str(source), pagesize=(595, 842))
    drawing.setFont(font(), 12)
    for i in range(1, 23):
        drawing.drawString(
            60,
            760 - (i - 1) * 30,
            f"{i}. Отгрузка {hashlib.sha256(str(i).encode()).hexdigest()[:24]} и оплата товара.",
        )
    randomizer = random.Random(144)
    for x in (20, 550):
        for y in range(80, 761, 68):
            for row in range(6):
                for column in range(6):
                    if randomizer.getrandbits(1):
                        drawing.rect(x + column * 2.5, y + row * 2.5, 1.5, 1.5, fill=1, stroke=0)
    drawing.save()
    snapshot = hashlib.sha256(source.read_bytes()).hexdigest()
    extractor = PdfDocumentExtractor(settings, TesseractOCR(settings), LibreOffice(settings))
    old = extractor.extract(source, source.name, tmp_path / "old", False, lambda _: None)
    old.graphics = []
    new = deepcopy(old)
    transform = (1.015, 0.01, 7, -0.01, 1.015, -3)
    expected = PageAlignment(1, 2, transform, 100, 0.99, 0)
    for e in new.elements:
        e.words = [
            replace(word, region=project_region(word.region, [expected])) for word in e.words
        ]
    new.pages = [deepcopy(old.pages[0]), deepcopy(old.pages[0])]
    new.pages[1].number = 2
    for doc in (old, new):
        for page in doc.pages:
            page.mode = "scanned"
    target = tmp_path / "transformed.pdf"
    drawing = canvas.Canvas(str(target), pagesize=(595, 842))
    drawing.drawString(40, 760, "Inserted cover")
    drawing.showPage()
    with render_page(source, 1, 2) as image:
        matrix = np.float32(
            [
                [transform[0], transform[1], transform[2] * 2],
                [transform[3], transform[4], transform[5] * 2],
            ]
        )
        warped = cv2.warpAffine(np.asarray(image), matrix, image.size, borderValue=(255, 255, 255))
        drawing.drawImage(ImageReader(Image.fromarray(warped)), 0, 0, width=595, height=842)
    drawing.save()
    new.pdf = str(target)
    scores = ImageComparer().measure(old, new)
    (alignment,) = new.page_alignments
    assert (alignment.old_page, alignment.new_page) == (1, 2)
    assert alignment.matrix == pytest.approx(transform, abs=1.5)
    assert not any(d.active for d in compare(old, new, visual_scores=scores).differences)
    assert hashlib.sha256(source.read_bytes()).hexdigest() == snapshot


@pytest.mark.parametrize(
    "after",
    [
        "Оплата составляет 50 процентов",
        "Оплата не производится",
        "Поставка в течение 90 дней",
        "Счёт 40817810000000001284",
    ],
)
def test_registered_pages_preserve_small_critical_changes(tmp_path, settings, after):
    """Реальный PDF-рендер проходит регистрацию, но критическая строка не становится unchanged."""
    from app.infrastructure.ocr import TesseractOCR
    from app.infrastructure.pdf import PdfDocumentExtractor
    from app.infrastructure.word import LibreOffice

    lines = [
        f"{i}. Пункт договора содержит условия поставки товара номер {i * 79}."
        for i in range(1, 34)
    ]
    before = {
        "Оплата составляет 50 процентов": "Оплата составляет 70 процентов",
        "Оплата не производится": "Оплата производится",
        "Поставка в течение 90 дней": "Поставка в течение 30 дней",
        "Счёт 40817810000000001284": "Счёт 40817810000000001234",
    }[after]
    extractor = PdfDocumentExtractor(settings, TesseractOCR(settings), LibreOffice(settings))
    docs = []
    for name, text in (("old", before), ("new", after)):
        source = pdf(tmp_path / f"{name}.pdf", lines[:16] + ["17. " + text] + lines[17:])
        doc = extractor.extract(source, source.name, tmp_path / name, False, lambda stage: None)
        for page in doc.pages:
            page.mode = "scanned"
        docs.append(doc)
    scores = ImageComparer().measure(*docs)
    assert docs[1].page_alignments
    result = compare(*docs, visual_scores=scores)
    assert any(
        d.active and (d.old_section == "17" or d.new_section == "17") for d in result.differences
    )


def test_wrong_page_or_blank_surface_cannot_create_registration(tmp_path, settings):
    """Отсутствие опор оставляет прежнее сопоставление, а не выдумывает преобразование."""
    old = version(["Исходник"], "pdf")
    new = deepcopy(old)
    old.pdf = str(pdf(tmp_path / "old.pdf", ["Совершенно короткий документ"]))
    new.pdf = str(pdf(tmp_path / "new.pdf", ["Ничего общего"]))
    old.pages[0].mode = new.pages[0].mode = "scanned"
    ImageComparer().measure(old, new)
    assert not new.page_alignments
