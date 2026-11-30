# app/application/review.py
"""Логические строки пользовательского отчёта поверх неизменяемых доказательств diff."""

import hashlib
import json
import re
from collections import Counter, defaultdict
from collections.abc import Iterable

from app.domain.models import ComparisonJob, DocumentError, JobStatus
from app.domain.text import EquivalenceGroups, canonicalize
from app.domain.visibility import is_important, is_unverified

CONTENT = frozenset(
    {"number_modified", "text_modified", "text_added", "text_deleted", "table_modified"}
)
REPLACEMENTS = frozenset({"number_modified", "text_modified", "table_modified"})
BUCKETS = ("content", "signatures", "other", "unverified")
# Только явные поля сведений об электронной подписи. Не договорные сроки,
# реквизиты, ФИО в преамбуле или произвольный текст около печати.
SIGNATURE_FIELD = re.compile(
    r"^\s*(?:серийный\s+номер\s+сертификата|отпечаток\s+сертификата|"
    r"идентификатор\s+(?:электронной\s+)?подписи|"
    r"сертификат\s+(?:ключа\s+проверки\s+)?электронной\s+подписи|"
    r"владелец\s+сертификата|срок\s+действия\s+сертификата|"
    r"дата\s+и\s+время\s+подписания|дата\s+подписания|время\s+подписания|дата|время|подписано)"
    r"\s*[:：]\s*\S",
    re.IGNORECASE,
)
SIGNATURE_MARKER = re.compile(
    r"^\s*(?:документ\s+подписан\s+(?:усиленной\s+|квалифицированной\s+)*"
    r"электронной\s+подписью|сведения\s+об\s+электронной\s+подписи|"
    r"информация\s+об\s+электронной\s+подписи)\b",
    re.IGNORECASE,
)
CERTIFICATE_ID = re.compile(r"^\s*сертификат\s*[:：]?\s*[a-f0-9:\s-]{16,}\s*$", re.IGNORECASE)
SIGNING_VALUE = re.compile(
    r"^\s*\d{2}[.]\d{2}[.]\d{4}(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?\s*$|^\s*\d{1,2}:\d{2}(?::\d{2})?\s*$"
)
GRAPHIC_SIGNATURE = re.compile(r"цветная печать|рукописная подпись", re.IGNORECASE)
SHARED_UNIT = re.compile(
    r"^([ \t]+(?:день|дня|дней|суток|сутки|месяц(?:а|ев)?|год(?:а|ов)?|лет|"
    r"недел(?:я|и|ь)|руб(?:ль|ля|лей|\.)?|процент(?:а|ов)?)(?!\w))",
    re.IGNORECASE,
)
PRIORITY_TEXT = re.compile(
    r"\b(?:не|нельзя|обязан|обязуется|вправе|оплат\w*|срок\w*|"
    r"ответственност\w*|штраф\w*|неустойк\w*|гаранти\w*|"
    r"инн|кпп|огрн|бик|аванс\w*)\b",
    re.IGNORECASE,
)
# Датам подписания нельзя автоматически присваивать служебный статус только
# из-за названия поля. Требуется соседняя идентифицированная запись сертификата.
NEEDS_SIGNATURE_CONTEXT = re.compile(r"^\s*(?:дата|время|срок действия)\b", re.IGNORECASE)
BUSINESS_TEXT = re.compile(
    r"\b(?:инн|кпп|огрн|бик|расч[её]тный\s+сч[её]т|"
    r"обяз(?:ан|уется|ательство)|вправе|неустойк\w*|штраф\w*|"
    r"оплат\w*|поставк\w*|исполнени\w*)\b",
    re.IGNORECASE,
)


def _pages(item: dict, side: str) -> tuple[int, ...]:
    """Возвращает только страницы реальных геометрических якорей."""
    return tuple(sorted({r["page"] for r in item.get(side + "_regions", [])}))


def _element_bounds(element: dict) -> dict[int, tuple[float, float, float, float]]:
    """Строит границы поля отдельно для каждой страницы."""
    result = {}
    for word in element.get("words", []):
        region = word.get("region", {})
        if not all(k in region for k in ("page", "x0", "x1", "y0", "y1")):
            continue
        page = region["page"]
        a, b, c, d = result.get(page, (region["x0"], region["y0"], region["x1"], region["y1"]))
        result[page] = (
            min(a, region["x0"]),
            min(b, region["y0"]),
            max(c, region["x1"]),
            max(d, region["y1"]),
        )
    return result


def _near(left: dict, right: dict) -> bool:
    """Проверяет соседство полей в одной колонке, не смешивая соседние подписи."""
    return any(
        max(0, left[p][1] - right[p][3], right[p][1] - left[p][3]) <= 90
        and min(left[p][2], right[p][2]) > max(left[p][0], right[p][0])
        for p in left.keys() & right.keys()
    )


def _signature_elements(elements: list[dict]) -> dict[str, str]:
    """Ограничивает эвристику отдельными полями с явным происхождением."""
    explicit = []
    conditional = []
    combined = set()
    for element in elements:
        text = element.get("text", "").strip()
        if element.get("attributes", {}).get("signature_block"):
            explicit.append(element)
            continue
        if not text or len(text) > 800 or BUSINESS_TEXT.search(text):
            continue
        # Не маркируем полноценный нумерованный договорный абзац.
        if re.match(r"^\d+(?:\.\d+)*[.)]?\s", text):
            continue
        lines = text.splitlines()
        bundled = (
            len(lines) > 1
            and CERTIFICATE_ID.fullmatch(lines[0])
            and all(
                SIGNATURE_FIELD.match(line) or SIGNING_VALUE.fullmatch(line) for line in lines[1:]
            )
        )
        if bundled:
            combined.add(element["id"])
        if SIGNATURE_MARKER.match(text) or CERTIFICATE_ID.fullmatch(text) or bundled:
            explicit.append(element)
        elif SIGNATURE_FIELD.match(text) or SIGNING_VALUE.fullmatch(text):
            if (
                NEEDS_SIGNATURE_CONTEXT.match(text)
                or SIGNING_VALUE.fullmatch(text)
                or re.match(r"^подписано", text, re.I)
            ):
                conditional.append(element)
            else:
                explicit.append(element)
    accepted = list(explicit)
    positions = {element["id"]: i for i, element in enumerate(elements)}
    adjacent = {}
    associated = {}
    for element in conditional:
        bounds = _element_bounds(element)
        nearby = [
            e
            for e in explicit
            if e.get("section", "") == element.get("section", "")
            and _near(bounds, _element_bounds(e))
        ]
        if nearby:
            accepted.append(element)
            if len(nearby) == 1:
                associated[element["id"]] = nearby[0]["id"]
        else:
            anchors = [
                e
                for e in explicit
                if e.get("section", "") == element.get("section", "")
                and abs(positions[e["id"]] - positions[element["id"]]) <= 3
                and (not bounds or not _element_bounds(e))
            ]
            if len(anchors) == 1:
                anchor = anchors[0]["id"]
                adjacent[element["id"]] = adjacent[anchor] = "adjacent:" + anchor
                accepted.append(element)
    for field, anchor in associated.items():
        if anchor in adjacent:
            adjacent[field] = adjacent[anchor]
    blocks = []
    mapped = {}
    for element in sorted(
        accepted,
        key=lambda e: min(
            ((p, *box[1:2], box[0]) for p, box in _element_bounds(e).items()), default=(10**9, 0, 0)
        ),
    ):
        if element["id"] in adjacent:
            mapped[element["id"]] = adjacent[element["id"]]
            continue
        explicit_id = element.get("attributes", {}).get("signature_block")
        if explicit_id:
            mapped[element["id"]] = "explicit:" + explicit_id
            continue
        text = element.get("text", "")
        field = (
            ("дата" if "." in text else "время")
            if SIGNING_VALUE.fullmatch(text)
            else re.split("[:：]", text, maxsplit=1)[0].strip().casefold()
        )
        found = next(
            (
                block
                for block in reversed(blocks)
                if field not in block["fields"]
                and block["section"] == element.get("section", "")
                and _near(_element_bounds(element), block["bounds"])
            ),
            None,
        )
        if found is None:
            found = {
                "id": f"block:{len(blocks)}",
                "fields": set(),
                "section": element.get("section", ""),
                "bounds": {},
            }
            blocks.append(found)
        found["fields"].add(field)
        found["bounds"] = _element_bounds(element)
        mapped[element["id"]] = found["id"]
    # Номер сертификата товара сам по себе не доказывает наличие ЭП.
    evidenced = {
        mapped[element["id"]]
        for element in accepted
        if element["id"] in mapped
        and (
            element in conditional
            or element["id"] in combined
            or element.get("attributes", {}).get("signature_block")
            or SIGNATURE_MARKER.match(element.get("text", ""))
            or re.search(
                r"электронной\s+подписи|идентификатор\s+подписи",
                element.get("text", ""),
                re.IGNORECASE,
            )
        )
    }
    return {key: value for key, value in mapped.items() if value in evidenced}


def _bucket(item: dict, signatures: dict[str, dict[str, str]]) -> str:
    """Отделяет подтверждённые поля подписи от договорных условий и сомнений."""
    if is_unverified(item) or item.get("status") != "confirmed":
        return "unverified"
    category = item["category"]
    if category.startswith("graphic_"):
        # Общее название «печать, подпись или графика» не является доказательством.
        values = [item.get(side + "_text", "") for side in ("old", "new")]
        evidence = [value for value in values if value]
        if evidence and all(GRAPHIC_SIGNATURE.search(value) for value in evidence):
            return "signatures"
        return "other"
    sides = [side for side in ("old", "new") if item.get(side + "_text")]
    if sides and all(item.get(side + "_element") in signatures[side] for side in sides):
        return "signatures"
    return "content" if category in CONTENT else "other"


def _identity(item: dict) -> tuple:
    """Не смешивает одинаковые слова в разных местах и реальные разные координаты."""
    return tuple(
        json.dumps(item.get(key), ensure_ascii=False, sort_keys=True)
        for key in (
            "category",
            "status",
            "old_text",
            "new_text",
            "old_section",
            "new_section",
            "old_element",
            "new_element",
            "old_range",
            "new_range",
            "old_regions",
            "new_regions",
        )
    )


def _sources(item: dict) -> set[str]:
    """Сохраняет подтверждение ИИ у исходного алгоритмического события."""
    sources = {item.get("source", "deterministic")}
    if item.get("verified_by") in {"ai_visual", "ai_and_independent_text", "algorithms_and_ai"}:
        sources.add("ai")
    return sources


def _span(item: dict, side: str, elements: dict[str, dict]) -> tuple[int, int] | None:
    """Принимает диапазон только при точном совпадении сохранённого текста."""
    element = elements.get(item.get(side + "_element"))
    span = item.get(side + "_range")
    if not element or not span or len(span) != 2:
        return None
    text = element.get("text", "")
    start, end = span
    if not 0 <= start < end <= len(text):
        return None
    # Не восстанавливаем текст из устаревшего OCR, если локальный диапазон
    # не соответствует уже уточнённому содержанию Difference.
    if text[start:end].strip() != item.get(side + "_text", "").strip():
        return None
    return start, end


def _joinable(
    left: dict,
    right: dict,
    elements: dict[str, dict[str, dict]],
    exclusions: EquivalenceGroups = (),
) -> bool:
    """Объединяет соседние замены только через одинаковый сохранённый контекст."""
    if left["category"] not in REPLACEMENTS or right["category"] not in REPLACEMENTS:
        return False
    gaps = []
    for side in ("old", "new"):
        key = side + "_element"
        if not left.get(key) or left[key] != right.get(key):
            return False
        a, b = _span(left, side, elements[side]), _span(right, side, elements[side])
        if not a or not b or not 0 <= b[0] - a[1] <= 24:
            return False
        if _pages(left, side) != _pages(right, side) or not _pages(left, side):
            return False
        gap = elements[side][left[key]]["text"][a[1] : b[0]]
        if re.search(r"[,.:!?;]", gap) or len(gap.split()) > 2:
            return False
        gaps.append(canonicalize(gap, exclusions).text)
    return gaps[0] == gaps[1]


def _logical_text(items: list[dict], side: str, elements: dict, bucket: str) -> str:
    """Собирает полные значения из доказанных диапазонов или отдельных полей."""
    if len(items) == 1 and bucket != "signatures":
        return items[0].get(side + "_text", "")
    if bucket == "content":
        a, b = _span(items[0], side, elements[side]), _span(items[-1], side, elements[side])
        if a and b:
            return elements[side][items[0][side + "_element"]]["text"][a[0] : b[1]]
    # Полные значения каждого атомарного события остаются в members.
    # Для подписи показываем полные изменённые поля, если они доступны.
    values = []
    seen = set()
    for item in items:
        value = item.get(side + "_text", "")
        if not value:
            continue
        element_id = item.get(side + "_element")
        element = elements[side].get(element_id)
        if bucket == "signatures" and element:
            value = element.get("text", value)
        key = (element_id or item["id"], value)
        if key not in seen:
            values.append(value)
            seen.add(key)
    text = "\n".join(values)
    if bucket == "signatures":
        text = re.sub(
            r"(?im)^Дата(?: подписания)?\s*[:：]\s*([^\n]+)\nВремя(?: подписания)?\s*[:：]\s*([^\n]+)",
            r"Дата и время подписания: \1 \2",
            text,
        )
        text = re.sub(r"(?m)^(\d{2}\.\d{2}\.\d{4})\n(\d{1,2}:\d{2}(?::\d{2})?)$", r"\1 \2", text)
    return text


def _shared_unit(items: list[dict], elements: dict) -> dict[str, str]:
    """Показывает общую единицу измерения рядом с объединённой заменой."""
    suffixes = {}
    for side in ("old", "new"):
        item = items[-1]
        span = _span(item, side, elements[side])
        if not span:
            return {}
        text = elements[side][item[side + "_element"]]["text"]
        found = SHARED_UNIT.match(text[span[1] :])
        if not found:
            return {}
        suffixes[side] = found[1]
    if suffixes["old"].strip().casefold() != suffixes["new"].strip().casefold():
        return {}
    return suffixes


def _page_sort(item: dict) -> tuple:
    """Упорядочивает по реальной странице и положению первого якоря."""
    for side in ("old", "new"):
        areas = item.get(side + "_regions", [])
        if areas:
            region = min(areas, key=lambda r: (r["page"], r["y0"], r["x0"]))
            return region["page"], region["y0"], region["x0"], item["id"]
    return 10**9, 0, 0, item["id"]


def _row(items: list[dict], bucket: str, elements: dict) -> dict:
    """Сохраняет все атомы и привязывает идентификатор к текущему содержанию строки."""
    ids = sorted({identifier for item in items for identifier in item.get("_ids", [item["id"]])})
    # id и координаты остаются реальным якорем. Остальные атомы открываются
    # отдельно в деталях, а не получают вымышленные координаты.
    anchor = next((i for i in items if i.get("old_regions") and i.get("new_regions")), items[0])
    result = {k: v for k, v in anchor.items() if not k.startswith("_")}
    result.update(
        bucket=bucket,
        important=any(is_important(item) for item in items),
        member_ids=ids,
        categories=sorted({item["category"] for item in items}),
        members=[{k: v for k, v in item.items() if not k.startswith("_")} for item in items],
        sources=sorted(
            {
                source
                for item in items
                for source in item.get("_sources", [item.get("source", "deterministic")])
            }
        ),
        old_pages=sorted({page for item in items for page in _pages(item, "old")}),
        new_pages=sorted({page for item in items for page in _pages(item, "new")}),
        old_text=_logical_text(items, "old", elements, bucket),
        new_text=_logical_text(items, "new", elements, bucket),
    )
    if bucket == "signatures" and anchor["category"].startswith("graphic_"):
        result["display_note"] = "Печать/подпись отличаются — проверьте визуально"
        result["reason"] = result["display_note"]
    if bucket == "signatures" and len(items) > 1:
        result["title"] = "Изменились сведения о подписи / сертификате"
    elif bucket == "content" and len(items) > 1:
        section = result.get("old_section") or result.get("new_section")
        result["title"] = f"Пункт {section} — изменение текста" if section else "Изменение текста"
    if bucket == "content":
        for side, unit in _shared_unit(items, elements).items():
            result[side + "_text"] += unit
    facts = [
        bucket,
        ids,
        [_identity(item) for item in items],
        result["old_text"],
        result["new_text"],
        result["sources"],
    ]
    result["review_id"] = (
        "r-"
        + hashlib.sha256(json.dumps(facts, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    )
    return result


def _signature_groups(items: list[dict], blocks: dict[str, dict[str, str]]) -> list[list[dict]]:
    """Связывает блоки подписи реальными парными событиями, включая односторонние поля."""
    groups: list[tuple[set[tuple[str, str]], list[dict]]] = []
    for item in items:
        nodes = {
            (side, blocks[side][item[side + "_element"]])
            for side in ("old", "new")
            if item.get(side + "_element") in blocks[side]
        }
        joined = [group for group in groups if nodes & group[0]]
        members = [item]
        for group in joined:
            nodes.update(group[0])
            members.extend(group[1])
            groups.remove(group)
        groups.append((nodes, members))
    return [members for _, members in groups]


def review_rows(data: dict) -> list[dict]:
    """Группирует только подтверждённые факты, сохраняя все непроверенные записи."""
    elements = {
        side: {item["id"]: item for item in data[side].get("elements", [])}
        for side in ("old", "new")
    }
    signature_elements = {
        side: _signature_elements(list(items.values())) for side, items in elements.items()
    }
    # Только однозначные одиночные пары. Одинаковая подпись карточки или
    # графическое описание сами по себе не доказывают равенство.
    matched = {
        (match["old"][0], match["new"][0])
        for match in data.get("matches", [])
        if len(match.get("old", [])) == len(match.get("new", [])) == 1
        and not match.get("moved")
        and match.get("confidence", 0) >= 0.65
    }
    unique = {}
    for item in data["differences"]:
        if not item.get("active", True) or item["category"] in {
            "formatting_changed",
            "table_structure_changed",
        }:
            continue
        pair = (item.get("old_element"), item.get("new_element"))
        if (
            item["category"] in REPLACEMENTS
            and item.get("status") == "confirmed"
            and not is_unverified(item)
            and pair in matched
            and item.get("old_text") == item.get("new_text")
            and all(_span(item, side, elements[side]) for side in ("old", "new"))
            and " ".join(elements["old"][pair[0]]["text"].split())
            == " ".join(elements["new"][pair[1]]["text"].split())
        ):
            continue
        key = _identity(item)
        if not any(
            item.get(side + "_element") or item.get(side + "_regions") for side in ("old", "new")
        ):
            key = (*key, item["id"])
        if key not in unique:
            unique[key] = {
                **item,
                "_ids": [item["id"]],
                "_sources": _sources(item),
            }
        else:
            unique[key]["_ids"].append(item["id"])
            unique[key]["_sources"].update(_sources(item))
    content = defaultdict(list)
    signatures = []
    rows = []
    for item in unique.values():
        bucket = _bucket(item, signature_elements)
        if (
            bucket == "content"
            and item["category"] in REPLACEMENTS
            and all(_span(item, side, elements[side]) for side in ("old", "new"))
        ):
            content[item["old_element"], item["new_element"]].append(item)
        elif bucket == "signatures" and not item["category"].startswith("graphic_"):
            signatures.append(item)
        else:
            rows.append(_row([item], bucket, elements))
    for group in content.values():
        group.sort(key=lambda item: (item["old_range"][0], item["new_range"][0], item["id"]))
        current = []
        for item in group:
            if current and (not _joinable(current[-1], item, elements) or len(current) >= 12):
                rows.append(_row(current, "content", elements))
                current = []
            current.append(item)
        if current:
            rows.append(_row(current, "content", elements))
    for group in _signature_groups(signatures, signature_elements):
        rows.append(_row(sorted(group, key=_page_sort), "signatures", elements))

    def order(item):
        """Ставит содержательные условия перед подписями и служебными свойствами."""
        important = item["bucket"] == "content" and (
            bool(set(item["categories"]) & {"number_modified", "text_added", "text_deleted"})
            or bool(PRIORITY_TEXT.search(item["old_text"] + " " + item["new_text"]))
        )
        return (
            not item.get("important"),
            BUCKETS.index(item["bucket"]),
            not important,
            _page_sort(item),
        )

    return sorted(rows, key=order)


def review_statistics(rows: list[dict]) -> dict[str, int]:
    """Считает логические строки, отдельно сохраняя число непроверенных областей."""
    counts = Counter(row["bucket"] for row in rows)
    return {
        "total": sum(counts[bucket] for bucket in BUCKETS if bucket != "unverified"),
        **{bucket: counts[bucket] for bucket in BUCKETS},
        "rows": len(rows),
    }


def filter_rows(
    rows: list[dict],
    categories: Iterable[str] | None = (),
    buckets: Iterable[str] | None = (),
    status: str = "",
    show_unverified: bool = False,
) -> list[dict]:
    """Категория выбирает логическую строку целиком, не отдельные её атомы."""
    categories = {categories} if isinstance(categories, str) else set(categories or ())
    buckets = {buckets} if isinstance(buckets, str) else set(buckets or ())
    return [
        row
        for row in rows
        if (show_unverified or row.get("important") or row["bucket"] != "unverified")
        and (
            not buckets or row["bucket"] in buckets or row.get("important") and "content" in buckets
        )
        and (
            not categories
            or categories.intersection(row["categories"])
            or "unverified_region" in categories
            and row["bucket"] == "unverified"
        )
        and (
            not status
            or status == "unverified"
            and row["bucket"] == "unverified"
            or status == row["status"]
            and (status != "confirmed" or row["bucket"] != "unverified")
        )
    ]


def review_list(
    data: dict,
    categories: Iterable[str] | None = (),
    buckets: Iterable[str] | None = (),
    status: str = "",
    show_unverified: bool = False,
    offset: int = 0,
    limit: int = 200,
) -> dict:
    """Возвращает страницы списка и согласованные счётчики из одной проекции."""
    rows = review_rows(data)
    selected = filter_rows(rows, categories, buckets, status, show_unverified)
    return {
        "statistics": review_statistics(rows),
        "filtered_statistics": review_statistics(selected),
        "total": len(selected),
        "items": selected[offset : offset + limit],
    }


def review_report(
    data: dict,
    job: ComparisonJob,
    categories: Iterable[str] | None = (),
    buckets: Iterable[str] | None = (),
    status: str = "",
    show_unverified: bool = False,
    ids: Iterable[str] | None = None,
) -> dict:
    """Формирует отчёт по текущему фильтру либо точному набору подтверждённых строк."""
    rows = review_rows(data)
    if ids is not None:
        if job.status not in {JobStatus.COMPLETED, JobStatus.WARNINGS}:
            raise DocumentError("Дождитесь завершения сравнения", status_code=409)
        wanted = set(ids)
        selected = [
            row for row in rows if row["review_id"] in wanted and row["bucket"] != "unverified"
        ]
        if not wanted or len(selected) != len(wanted):
            raise ValueError("Отмеченные различия изменились или недоступны. Обновите список.")
    else:
        selected = filter_rows(rows, categories, buckets, status, show_unverified)
    return {
        "review": True,
        "marked_only": ids is not None,
        "old_name": data["old"]["name"],
        "new_name": data["new"]["name"],
        "ai_full": bool(job.ai_full),
        "ai_unverified": bool(job.ai_unverified),
        "ai_status": data.get("ai_status", "not_requested"),
        "warnings": list(data.get("warnings", [])),
        "unverified_total": sum(row["bucket"] == "unverified" for row in rows),
        "statistics": review_statistics(selected),
        "differences": selected,
    }
