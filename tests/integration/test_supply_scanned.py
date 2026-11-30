# tests/integration/test_supply_scanned.py
"""Приватная пара сканов: независимые факты матрицы, контроль ложных правок и оригиналов."""

import hashlib
import json
import re
from dataclasses import asdict

import pytest

from app.application.ai_review import AILimits, AIReviewCoordinator
from app.application.review import filter_rows, review_rows
from app.bootstrap import load_exclusions
from app.domain.comparison import compare
from app.domain.models import AIModes
from app.domain.visibility import is_unverified
from app.infrastructure.ocr import TesseractOCR
from app.infrastructure.pdf import PdfDocumentExtractor
from app.infrastructure.verifier import SharedVlmVerifier
from app.infrastructure.visual_compare import ImageComparer
from app.infrastructure.word import LibreOffice
from app.settings import ROOT, Settings


def matrix_audit(result, matrix):
    """Сопоставляет факты по независимо размеченным сторонам, страницам и областям, а не числу строк."""
    active = [d for d in result.differences if d.active]
    facts = []
    for expected in matrix["changes"]:
        region = expected.get("review_roi_normalized")
        page = result.new.pages[expected["new_page"] - 1]
        candidates = []
        for item in active:
            if not any(r.page == expected["new_page"] for r in item.new_regions):
                continue
            if region and not any(
                r.x1 > region[0] * page.width
                and r.x0 < region[2] * page.width
                and r.y1 > region[1] * page.height
                and r.y0 < region[3] * page.height
                for r in item.new_regions
            ):
                continue
            if expected["expected_bucket"] == "content":
                if (
                    item.category == "text_added"
                    and item.new_text == expected["new_text"]
                    and not is_unverified(item)
                    or "handwritten_content" in item.subcategories
                    and is_unverified(item)
                ):
                    candidates.append(item)
            elif item.category == "graphic_added" and not is_unverified(item):
                candidates.append(item)
        facts.append(
            dict(
                id=expected["id"],
                passed=bool(candidates),
                confirmed=any(not is_unverified(d) for d in candidates),
                differences=[d.id for d in candidates],
            )
        )
    content = next(c for c in matrix["changes"] if c["expected_bucket"] == "content")
    # Все печатные условия этой пары вручную подтверждены как совпадающие.
    false_changes = [
        d.id
        for d in active
        if not is_unverified(d)
        and d.category
        in {"text_added", "text_deleted", "text_modified", "number_modified", "table_modified"}
        and d.new_text != content["new_text"]
    ]
    controls = []
    for control in matrix["unchanged_controls"]:
        correspondence = any(
            m.old_page == control["old_page"] and m.new_page == control["new_page"]
            for m in result.new.page_alignments
        )
        located = []
        for side in ("old", "new"):
            document = getattr(result, side)
            page = document.pages[control[side + "_page"] - 1]
            clause = control[side + "_clause"]
            if control["control_kind"] == "graphic_presence":
                areas = [
                    g.region
                    for g in document.graphics
                    if g.region.page == page.number
                    and (
                        g.region.y0 > 0.88 * page.height
                        if clause == "Колонтитул"
                        else g.region.y0 < 0.88 * page.height
                    )
                ]
            else:
                elements = [
                    e
                    for e in document.elements
                    if (e.section == clause if re.fullmatch(r"\d+(?:\.\d+)*", clause) else True)
                ]
                party = control.get("party", "").casefold()
                if control["control_kind"] == "requisite":
                    elements = [e for e in elements if e.attributes.get("party") == party]
                areas = [
                    w.region
                    for e in elements
                    for w in e.words
                    if w.region.page == page.number
                    and (w.region.y0 > 0.88 * page.height if clause == "Колонтитул" else True)
                ]
            located.append(bool(areas))
        controls.append(
            dict(
                id=control["id"],
                correspondence=correspondence,
                localized=all(located),
                false_confirmed=bool(false_changes),
            )
        )
    graphic_errors = [
        d.id
        for d in active
        if not is_unverified(d) and d.category in {"graphic_deleted", "graphic_modified"}
    ]
    audit = [
        dict(
            report_row=row["report_row"],
            classification=row["classification"],
            result=("fact_localized" if all(f["passed"] for f in facts) else "fact_missing")
            if row["classification"] in {"partial_real_change", "graphic_uncertain"}
            else ("no_false_confirmed" if not false_changes else "false_change_present"),
        )
        for row in matrix["report_audit"]
    ]
    return dict(
        changes=facts,
        controls=controls,
        false_changes=false_changes,
        graphic_errors=graphic_errors,
        report_audit=audit,
        unresolved=len({d.uncertainty_id or d.id for d in active if is_unverified(d)}),
    )


@pytest.fixture
def scanned_result(settings, tmp_path):
    """Прогоняет свежие оригиналы настоящими OCR/OpenCV; кэш предыдущего результата не используется."""
    source = ROOT / "examples/supply_a5581_scanned"
    paths = [
        source / name
        for name in ("old.pdf", "new.pdf", "expected_matrix.json", "actual_report.pdf")
    ]
    if not all(p.is_file() for p in paths):
        pytest.skip("Приватные сканы и ручная матрица отсутствуют")
    hashes = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}
    configured = settings.model_copy(update={"process_timeout_seconds": 120})
    ocr = TesseractOCR(configured)
    extractor = PdfDocumentExtractor(configured, ocr, LibreOffice(configured))
    docs = [
        extractor.extract(paths[index], paths[index].name, tmp_path / side, False, lambda _: None)
        for index, side in enumerate(("old", "new"))
    ]
    result = compare(
        *docs,
        ImageComparer().measure(*docs),
        load_exclusions(configured),
        load_exclusions(configured, "ocr"),
    )
    extractor.recheck(result, lambda _: None)
    matrix = json.loads(paths[2].read_text(encoding="utf-8"))
    yield result, matrix, configured, ocr
    assert all(hashlib.sha256(p.read_bytes()).hexdigest() == value for p, value in hashes.items())


@pytest.mark.real
@pytest.mark.integration
def test_supply_scanned_without_ai(scanned_result, tmp_path):
    """Семь фактов остаются локализованы, рукопись без модели не выдумывается и не скрывается."""
    result, matrix, _, _ = scanned_result
    audit = matrix_audit(result, matrix)
    (tmp_path / "matrix-without-ai.json").write_text(
        json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    assert len(audit["changes"]) == 7 and all(row["passed"] for row in audit["changes"]), audit
    assert len(audit["controls"]) == 62 and all(row["correspondence"] for row in audit["controls"])
    assert not audit["false_changes"] and not audit["graphic_errors"], audit
    assert all(row["localized"] for row in audit["controls"]), audit
    assert len(audit["report_audit"]) == 35
    assert len(result.new.page_alignments) == 4
    rows = filter_rows(
        review_rows(asdict(result)), buckets=["content", "signatures"], show_unverified=False
    )
    warnings = [r for r in rows if r.get("important")]
    assert len(warnings) == 1 and warnings[0]["status"] == "unverified"
    assert len(matrix["technical_non_changes"]) == 4


@pytest.mark.real
@pytest.mark.external
@pytest.mark.integration
def test_supply_scanned_live_targeted_ai(scanned_result, tmp_path):
    """Явный внешний прогон сверяет реальную модель; endpoint берётся из обычных Settings."""
    result, matrix, configured, ocr = scanned_result
    model_settings = Settings(_env_file=None)
    configured = configured.model_copy(
        update={"shared_vlm_base_url": model_settings.shared_vlm_base_url}
    )
    coordinator = AIReviewCoordinator(SharedVlmVerifier(configured, ocr=ocr), AILimits())
    coordinator.verify(result, lambda _: None, modes=AIModes(unverified=True))
    audit = matrix_audit(result, matrix)
    audit["requests"] = sum(unit.attempts for unit in result.ai_review.units)
    (tmp_path / "matrix-with-ai.json").write_text(
        json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    assert all(row["passed"] and row["confirmed"] for row in audit["changes"]), audit
    assert not audit["false_changes"] and not audit["graphic_errors"], audit
    assert all(unit.old_regions and unit.new_regions for unit in result.ai_review.units)
    assert not result.ai_review.full.planned
    assert audit["unresolved"] == 0, audit
