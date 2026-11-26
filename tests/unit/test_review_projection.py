# tests/unit/test_review_projection.py
"""Регрессия пользовательских логических строк без изменения исходных доказательств."""

import io
from copy import deepcopy
from types import SimpleNamespace

import pytest
from pypdf import PdfReader

from app.application.review import review_list, review_report, review_rows, review_statistics
from app.infrastructure.reports import render_report


def region(page, y=100):
    return {"page": page, "x0": 40, "y0": y, "x1": 120, "y1": y + 12}


def element(identifier, text, page, y=100, section=""):
    return {
        "id": identifier,
        "text": text,
        "section": section,
        "kind": "paragraph",
        "words": [{"text": text, "start": 0, "end": len(text), "region": region(page, y)}],
    }


def diff(identifier, old, new, before, after, category="text_modified", status="confirmed"):
    def span(source, value):
        if not source or not value:
            return None
        start = source["text"].index(value)
        return [start, start + len(value)]

    return {
        "id": identifier,
        "category": category,
        "status": status,
        "title": "Пункт 4.2 — текст" if old and old.get("section") == "4.2" else "Изменение",
        "old_text": before,
        "new_text": after,
        "old_section": old.get("section", "") if old else "",
        "new_section": new.get("section", "") if new else "",
        "old_element": old["id"] if old else None,
        "new_element": new["id"] if new else None,
        "old_range": span(old, before),
        "new_range": span(new, after),
        "old_regions": [old["words"][0]["region"]] if old and before else [],
        "new_regions": [new["words"][0]["region"]] if new and after else [],
        "source": "deterministic",
        "active": True,
        "reason": "",
        "unverified_reason": "",
    }


@pytest.fixture
def example():
    old = element("a", "Срок оплаты: 5 рабочих дней.", 12, section="4.2")
    new = element("b", "Срок оплаты: 30 календарных дней.", 13, section="4.2")
    elements = {"old": [old], "new": [new]}
    differences = [
        diff("num", old, new, "5", "30", "number_modified"),
        diff("word", old, new, "рабочих", "календарных"),
    ]
    for i, (left, right, before, after) in enumerate(
        [
            (
                "Серийный номер сертификата: 123456789ABCDEF0",
                "Серийный номер сертификата: 223456789ABCDEF0",
                "1",
                "2",
            ),
            ("Дата подписания: 19.11.2026", "Дата подписания: 23.11.2026", "19", "23"),
            ("Время подписания: 10:40", "Время подписания: 11:12", "10:40", "11:12"),
        ]
    ):
        a = element(f"s{i}a", left, 38, 200 + 18 * i)
        b = element(f"s{i}b", right, 40, 200 + 18 * i)
        elements["old"].append(a)
        elements["new"].append(b)
        differences.append(diff(f"sign{i}", a, b, before, after, "number_modified"))
    a = element("reqa", "ИНН 1111111111", 38, 250)
    b = element("reqb", "ИНН 2222222222", 40, 250)
    elements["old"].append(a)
    elements["new"].append(b)
    differences.append(diff("inn", a, b, "1111111111", "2222222222", "number_modified"))
    differences.append(diff("uncertain", old, new, "рабочих", "календарных", status="unverified"))
    differences.append({**differences[0], "id": "dup", "source": "ai"})
    return {
        **{side: {"name": f"{side}.pdf", "elements": values} for side, values in elements.items()},
        "differences": differences,
        "warnings": [],
        "ai_status": "completed",
        "matches": [],
    }


def job():
    return SimpleNamespace(ai_full=False, ai_unverified=True, status="completed")


def test_logical_groups_keep_business_requisites_and_unverified(example):
    saved = deepcopy(example)
    rows = review_rows(example)
    assert review_statistics(rows) == {
        "total": 3,
        "content": 2,
        "signatures": 1,
        "other": 0,
        "unverified": 1,
        "rows": 4,
    }
    payment = next(row for row in rows if "num" in row["member_ids"])
    assert set(payment["member_ids"]) == {"num", "dup", "word"}
    assert payment["old_text"] == "5 рабочих дней"
    assert payment["new_text"] == "30 календарных дней"
    assert payment["old_pages"] == [12] and payment["new_pages"] == [13]
    sign = next(row for row in rows if row["bucket"] == "signatures")
    assert len(sign["members"]) == 3
    assert "123456789ABCDEF0" in sign["old_text"] and "11:12" in sign["new_text"]
    assert not any("inn" in row["member_ids"] for row in rows if row["bucket"] == "signatures")
    assert example == saved
    assert [r["review_id"] for r in review_rows(example)] == [r["review_id"] for r in rows]


def test_filters_and_selected_reports_share_rows(example):
    listed = review_list(example, buckets=["content", "signatures"], show_unverified=False)
    report = review_report(example, job(), buckets=["content", "signatures"])
    assert listed["total"] == len(report["differences"]) == 3
    assert listed["filtered_statistics"] == report["statistics"]
    assert listed["items"] == report["differences"]
    payment = listed["items"][0]
    assert review_report(example, job(), ids=[payment["review_id"]])["differences"] == [payment]
    assert review_list(example, buckets=["none"])["total"] == 0
    assert (
        review_list(example, categories=["number_modified"], buckets=["signatures"])["total"] == 1
    )
    assert (
        review_list(example, buckets=["unverified"], status="unverified", show_unverified=True)[
            "total"
        ]
        == 1
    )
    with pytest.raises(ValueError):
        review_report(example, job(), ids=["invalid"])
    warning = review_list(example, buckets=["unverified"], show_unverified=True)["items"][0]
    with pytest.raises(ValueError):
        review_report(example, job(), ids=[warning["review_id"]])


@pytest.mark.parametrize("bare", [False, True])
def test_short_certificate_labels_count_as_one_signature(example, bare):
    """Краткие поля подписи не увеличивают счётчик содержания; дата и время идут вместе."""
    example["differences"] = example["differences"][:5]
    example["old"]["elements"] = example["old"]["elements"][:4]
    example["new"]["elements"] = example["new"]["elements"][:4]
    for side in ("old", "new"):
        for i, item in enumerate(example[side]["elements"][1:]):
            item["text"] = (
                item["text"]
                .replace("Серийный номер сертификата:", "Сертификат:")
                .replace("Дата подписания:", "Дата:")
                .replace("Время подписания:", "Время:")
            )
            if bare and i > 0:
                item["text"] = item["text"].split(": ", 1)[1]
    rows = review_rows(example)
    assert review_statistics(rows)["content"] == 1
    signatures = [r for r in rows if r["bucket"] == "signatures"]
    assert len(signatures) == 1
    assert "19.11.2026 10:40" in signatures[0]["old_text"]


def test_stamp_note_hides_technical_reason_but_preserves_evidence(example):
    """Печать требует визуальной проверки; SSIM и одинаковые описания не являются текстовой правкой."""
    graphic = {
        **diff("stamp", None, None, "", "", "graphic_modified"),
        "old_text": "Цветная печать",
        "new_text": "Цветная печать",
        "old_regions": [region(7)],
        "new_regions": [region(7)],
        "reason": "Локальный SSIM: 0.9335",
    }
    example["differences"] = [graphic]
    row = review_rows(example)[0]
    assert row["display_note"] == "Печать/подпись отличаются — проверьте визуально"
    assert "SSIM" not in row["reason"]
    assert row["members"][0]["reason"] == graphic["reason"]
    text = "".join(
        p.extract_text()
        for p in PdfReader(io.BytesIO(render_report(review_report(example, job())))).pages
    )
    assert "SSIM" not in text


def test_certificate_in_one_multiline_element_and_long_id(example):
    """Единый блок подписи сохраняет длинный сертификат при посимвольном переносе PDF."""
    token = "abcdef0123456789" * 12 + "ea02"
    old = element("signature-a", f"Сертификат: {token}\nДата: 25.11.2026\nВремя: 12:30", 1)
    new = element("signature-b", f"Сертификат: {token}ff\nДата: 26.11.2026\nВремя: 13:40", 1)
    example["old"]["elements"] = [old]
    example["new"]["elements"] = [new]
    example["differences"] = [diff("certificate", old, new, old["text"], new["text"])]
    report = review_report(example, job())
    assert report["statistics"]["content"] == 0
    assert report["statistics"]["signatures"] == 1
    assert "25.11.2026 12:30" in report["differences"][0]["old_text"]
    pdf = render_report(report)
    text = "".join(p.extract_text() for p in PdfReader(io.BytesIO(pdf)).pages)
    assert token in "".join(text.split())
    assert "Подписано: 25.11.2026 12:30" in text
    import pdfplumber

    with pdfplumber.open(io.BytesIO(pdf)) as document:
        assert all(
            0 <= c["x0"] < c["x1"] <= page.width for page in document.pages for c in page.chars
        )


@pytest.mark.parametrize("missing", [(1, 2, 3), (1,), (2,)])
def test_signature_without_geometry_uses_unique_adjacent_certificate(example, missing):
    """Отсутствие геометрии полей не превращает однозначный блок подписи в договорные условия."""
    for side in ("old", "new"):
        for i in missing:
            example[side]["elements"][i]["words"] = []
    counts = review_statistics(review_rows(example))
    assert counts["content"] == 2  # Срок и ИНН остаются содержанием договора.
    assert counts["signatures"] == 1


def test_unrelated_signing_date_and_equal_graphic_descriptions_not_suppressed(example):
    old = element("da", "Дата подписания: 19.11.2026", 2, section="1")
    new = element("db", "Дата подписания: 23.11.2026", 2, section="1")
    example["old"]["elements"].append(old)
    example["new"]["elements"].append(new)
    example["differences"].append(diff("contract_date", old, new, "19", "23", "number_modified"))
    example["differences"].append(
        {
            **diff("graphic", None, None, "", "", "graphic_modified"),
            "old_text": "Графический элемент",
            "new_text": "Графический элемент",
            "old_regions": [region(2)],
            "new_regions": [region(2)],
        }
    )
    rows = review_rows(example)
    assert next(row for row in rows if row["id"] == "contract_date")["bucket"] == "content"
    assert next(row for row in rows if row["id"] == "graphic")["bucket"] == "other"


def test_product_certificate_without_signature_context_stays_content(example):
    """Самостоятельный сертификат товара не превращается в служебное поле подписи."""
    old = element("product-old", "Серийный номер сертификата: ABCDEF0123456789", 3, section="2")
    new = element("product-new", "Серийный номер сертификата: BBCDEF0123456789", 3, section="2")
    example["old"]["elements"].append(old)
    example["new"]["elements"].append(new)
    example["differences"].append(diff("product", old, new, "ABCDEF0123456789", "BBCDEF0123456789"))
    row = next(row for row in review_rows(example) if "product" in row["member_ids"])
    assert row["bucket"] == "content"


def test_same_displayed_value_removed_only_with_equal_full_matched_text(example):
    old = element("samea", "г. Химки", 5)
    new = element("sameb", "г. Химки", 4)
    example["old"]["elements"].append(old)
    example["new"]["elements"].append(new)
    example["differences"].append(diff("same", old, new, "Химки", "Химки"))
    example["matches"].append({"old": [old["id"]], "new": [new["id"]], "confidence": 1.0})
    assert not any("same" in row["member_ids"] for row in review_rows(example))
    new["text"] = "г. Химки, дом 2"
    assert any("same" in row["member_ids"] for row in review_rows(example))


def test_compact_pdf_and_marked_subset(example):
    report = review_report(example, job(), buckets=["content", "signatures"])
    pdf = render_report(report)
    text = "\n".join(p.extract_text() for p in PdfReader(io.BytesIO(pdf)).pages)
    assert "Содержание договора" in text and "Подписи и печати" in text
    assert "5 рабочих" in text and "30 календарных" in text
    assert "123456789ABCDEF0" in text
    assert "Статус / источник" not in text and "Отсутствуют" not in text
    payment = next(row for row in report["differences"] if "num" in row["member_ids"])
    pdf = render_report(review_report(example, job(), ids=[payment["review_id"]]))
    text = "\n".join(p.extract_text() for p in PdfReader(io.BytesIO(pdf)).pages)
    assert "5 рабочих" in text and "30 календарных" in text
    assert "123456789ABCDEF0" not in text and "2222222222" not in text


def test_ai_confirmation_of_algorithmic_atom_is_preserved(example):
    """Алгоритмический источник не теряет последующее подтверждение ИИ в строке и PDF."""
    example["differences"] = example["differences"][:2]
    example["differences"][0]["verified_by"] = "algorithms_and_ai"
    report = review_report(example, job())
    assert report["differences"][0]["sources"] == ["ai", "deterministic"]
    text = "".join(
        page.extract_text() for page in PdfReader(io.BytesIO(render_report(report))).pages
    )
    assert "ПодтвержденоИИ" in "".join(text.split())


def test_long_cells_are_not_truncated(example):
    report = review_report(example, job(), buckets=["content"])
    report["differences"][0]["old_text"] = (
        "Очень длинное условие договора. " * 900
    ) + "КОНЕЦ_ДОКАЗАТЕЛЬСТВА"
    pdf = render_report(report)
    pages = PdfReader(io.BytesIO(pdf)).pages
    assert len(pages) > 1
    assert "КОНЕЦ_ДОКАЗАТЕЛЬСТВА" in "".join(p.extract_text() for p in pages).replace("\n", "")


def test_report_numbers_are_not_wrapped_into_separate_digits(example):
    """Двузначные номера строк помещаются в колонку целиком."""
    report = review_report(example, job(), buckets=["content"])
    row = report["differences"][0]
    report["differences"] = [deepcopy(row) for _ in range(12)]
    text = "\n".join(
        page.extract_text() for page in PdfReader(io.BytesIO(render_report(report))).pages
    )
    assert "\n10\n" in text and "\n11\n" in text and "\n12\n" in text


@pytest.mark.parametrize("columns", [False, True])
def test_separate_signature_blocks_on_same_pages(example, columns):
    """Две подписи на одной странице не склеиваются; одностороннее поле остаётся в своём блоке."""
    for side in ("old", "new"):
        originals = list(example[side]["elements"][1:4])
        for original in originals:
            copied = deepcopy(original)
            copied["id"] += "-second"
            area = copied["words"][0]["region"]
            for key in ("x0", "x1") if columns else ("y0", "y1"):
                area[key] += 230
            example[side]["elements"].append(copied)
    originals = list(example["differences"][2:5])
    for original in originals:
        copied = deepcopy(original)
        copied["id"] += "-second"
        for side in ("old", "new"):
            copied[side + "_element"] += "-second"
            for area in copied[side + "_regions"]:
                for key in ("x0", "x1") if columns else ("y0", "y1"):
                    area[key] += 230
        example["differences"].append(copied)
    new = element("added-field", "Отпечаток сертификата: ABCDEF0123456789", 40, 255)
    example["new"]["elements"].append(new)
    example["differences"].append(diff("added-field", None, new, "", new["text"], "text_added"))
    rows = [row for row in review_rows(example) if row["bucket"] == "signatures"]
    assert len(rows) == 2
    assert sorted(len(row["members"]) for row in rows) == [3, 4]
    assert any(set(row["member_ids"]) == {"sign0", "sign1", "sign2", "added-field"} for row in rows)


def test_marked_ids_change_when_saved_evidence_changes(example):
    """Те же атомарные ID с изменённым содержимым не разрешают устаревший экспорт."""
    selected = review_rows(example)[0]["review_id"]
    example["differences"][0]["new_text"] = "300"
    with pytest.raises(ValueError):
        review_report(example, job(), ids=[selected])


def test_marked_report_waits_for_final_result(example):
    """Повторная ИИ-проверка блокирует экспорт прежнего набора отметок."""
    from app.domain.models import DocumentError

    pending = job()
    pending.status = "processing"
    with pytest.raises(DocumentError, match="завершения"):
        review_report(example, pending, ids=[review_rows(example)[0]["review_id"]])


@pytest.mark.parametrize("new_gap,expected", [(" вместо ", 2), ("\n", 1)])
def test_adjacent_atoms_require_same_context(example, new_gap, expected):
    """Перенос строки допустим; различный текст между атомами запрещает склейку."""
    old = element("context-old", "5 рабочих дней", 1)
    new = element("context-new", f"30{new_gap}календарных дней", 1)
    data = {
        "old": {"elements": [old]},
        "new": {"elements": [new]},
        "differences": [
            diff("a", old, new, "5", "30", "number_modified"),
            diff("b", old, new, "рабочих", "календарных"),
        ],
    }
    assert len(review_rows(data)) == expected
