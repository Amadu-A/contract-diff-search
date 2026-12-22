# tests/integration/test_excel_regression.py
"""Проверка полей, повторов и способов хранения времени в двух направлениях."""

import random
from collections import Counter
from datetime import date, datetime, time, timedelta

import pytest
from openpyxl import Workbook
from openpyxl.utils import get_column_letter
from openpyxl.utils.datetime import CALENDAR_MAC_1904

from app.domain.spreadsheet import compare_sheets
from tests.integration.test_excel import read_pair


def field_books(folder, seed, edit):
    """Формирует журнал по постоянному идентификатору поля, независимо от его координат."""
    rng = random.Random(seed)
    height, width = rng.randrange(3, 18), rng.randrange(3, 10)
    names = rng.sample(range(10000), width + 5)
    columns = list(range(width))
    first, second = sorted(rng.sample(columns[1:], 2))
    inserted = list(range(width, width + rng.randint(1, 4)))
    records = {}
    for i in range(height):
        for field in [*columns, *inserted]:
            n = names[field] * 100 + i
            records[i, field] = (
                f"R-{n}"
                if field == 0
                else (
                    n
                    if seed % 3 == 0
                    else f"категория {n}"
                    if seed % 3 == 1
                    else date(2003, 1, 1) + timedelta(days=n // 10)
                )
            )
    logs, paths = [], []
    for side in range(2):
        wb = Workbook()
        ws = wb.active
        ws.title = f"Выработка {seed}"
        order = columns.copy()
        if side and edit == "insert":
            order[first:first] = inserted
        if side and edit == "move":
            order[first], order[second] = order[second], order[first]
        start, left = rng.randrange(1, 10), rng.randrange(1, 6)
        log = {}
        if start > 1:
            ws.cell(1, left, "Данные за период")
            log[-2, 0] = (get_column_letter(left) + "1", "Данные за период")
        for j, field in enumerate(order, left):
            for row in range(-1, height):
                source = field
                if row < 0:
                    value = f"Показатель {names[field]}"
                else:
                    if side and edit == "swap":
                        source = {first: second, second: first}.get(field, field)
                    value = records[row, source]
                    if side and edit == "insert" and field == first:
                        value = f"пересмотрено {row}"
                index = start + row + 1
                ws.cell(index, j, value)
                log[row, field] = (get_column_letter(j) + str(index), str(value))
        path = folder / f"{side}.xlsx"
        wb.save(path)
        logs.append(log)
        paths.append(path)
    return paths, logs


def assert_journal(sheet, other, old, new):
    """Сверяет весь журнал, включая отсутствующую сторону и невидимые совпадения."""
    result = compare_sheets(sheet, other)
    assert result.mode == "aligned"
    expected, equal = Counter(), set()
    for key in old.keys() | new.keys():
        if key in old and key in new and old[key][1] == new[key][1]:
            equal.add((old[key][0], new[key][0]))
        else:
            expected[old.get(key), new.get(key)] += 1
    assert (
        Counter(
            (d.old and (d.old.address, d.old.value), d.new and (d.new.address, d.new.value))
            for d in result.differences
        )
        == expected
    )
    assert set(result.equal_pairs) == equal
    assert len(result.equal_pairs) == len(equal)


@pytest.mark.parametrize("seed", range(12))
@pytest.mark.parametrize("edit", ["swap", "insert", "move"])
def test_field_identity(tmp_path, settings, seed, edit):
    """Отличает правку данных от переноса поля с его заголовком при разных смещениях."""
    paths, (old, new) = field_books(tmp_path, seed, edit)
    (a,), (b,) = read_pair(paths, settings)
    assert_journal(a, b, old, new)
    assert_journal(b, a, new, old)


@pytest.mark.parametrize("mac", [False, True])
def test_time_representations(tmp_path, settings, mac):
    """Сопоставляет ISO и серийные значения, сохраняя различия ровно в миллисекунду."""
    paths = []
    for side in range(2):
        book = Workbook(iso_dates=bool(side))
        if side == 0 and mac:
            book.epoch = CALENDAR_MAC_1904
        tab = book.active
        items = [
            date(2026, 8, 19),
            datetime(2026, 8, 19),
            time(12, 30),
            time(17, 56, 1, 100000),
            datetime(2034, 3, 31, 23, 59, 59, 999000),
            datetime(2019, 5, 6, 11, 23, 54, 78000),
            time(0),
            time(8, 15, 2, 1000 * side),
            datetime(2015, 7, 1, 1, 2, 3, 1000 * side),
            datetime(2010, 3, 4, 17, 18, 19 + side),
        ]
        for i, value in enumerate(items):
            tab.append([f"Событие {i}", value])
        path = tmp_path / f"clock-{side}.xlsx"
        book.save(path)
        paths.append(path)
    (a,), (b,) = read_pair(paths, settings)
    for left, right in ((a, b), (b, a)):
        result = compare_sheets(left, right)
        assert result.mode == "aligned"
        assert len(result.equal_pairs) == 17
        assert [(d.old.address, d.new.address) for d in result.differences] == [
            ("B8", "B8"),
            ("B9", "B9"),
            ("B10", "B10"),
        ]


@pytest.mark.parametrize("repeat", [2, 4, 9])
def test_repeat_gap(tmp_path, settings, repeat):
    """Проверяет одинаковое решение в конце листа и между двумя устойчивыми границами."""
    paths = []
    for side in range(2):
        wb = Workbook()
        wb.active.title = "Хвост"
        for tab in (wb.active, wb.create_sheet("Середина")):
            tab.cell(2, 1, "Начало")
            for r in range(repeat if side else 1):
                tab.cell(3 + r, 1, "Резерв")
            if tab != wb.active:
                tab.cell(4 + repeat, 1, "Конец")
        path = tmp_path / f"rows-{side}.xlsx"
        wb.save(path)
        paths.append(path)
    books = read_pair(paths, settings)
    for a, b in zip(*books, strict=True):
        forward, reverse = compare_sheets(a, b), compare_sheets(b, a)
        assert forward.mode == reverse.mode == "coordinate"
        assert forward.reason == reverse.reason
        assert set(forward.equal_pairs) == {(y, x) for x, y in reverse.equal_pairs}
        expected = [f"A{i}" for i in range(4, repeat + 3)]
        assert [d.new.address for d in forward.differences if not d.old] == expected
        assert [d.old.address for d in reverse.differences if not d.new] == expected
        assert len(forward.differences) == len(reverse.differences) == len(expected)


def test_temporal_formula_cache(tmp_path, settings):
    """Различает реальные и мнимые правки кэша, сохраняя буквальный текст как текст."""
    from lxml import etree

    from tests.integration.test_excel import rewrite

    paths = []
    for side in range(2):
        wb = Workbook()
        tab = wb.active
        for index in range(2):
            tab.append([str(index), "=1/2"])
            tab.cell(index + 1, 2).number_format = "hh:mm:ss.000"
        tab.append(["Код", "12:00:00" if side else time(12)])
        path = tmp_path / f"cache-{side}.xlsx"
        wb.save(path)

        def fill(parts, iso=side):
            """Записывает кэш от двух независимых представлений, без выполнения формул."""
            name = "xl/worksheets/sheet1.xml"
            xml = etree.fromstring(parts[name])
            for i, stamp in enumerate(("12:00", "12:00:00.001"), 1):
                cell = xml.find(f".//{{*}}c[@r='B{i}']")
                cell.set("t", "d" if iso else "n")
                cell.find("{*}v").text = stamp if iso else "0.5"
            parts[name] = etree.tostring(xml)

        rewrite(path, fill)
        paths.append(path)
    (a,), (b,) = read_pair(paths, settings)
    for left, right in ((a, b), (b, a)):
        comparison = compare_sheets(left, right)
        assert ("B1", "B1") in comparison.equal_pairs
        assert [(d.old.address, d.new.address, d.reasons) for d in comparison.differences] == [
            ("B2", "B2", ["Изменился сохранённый результат"]),
            ("B3", "B3", ["Изменился тип ячейки"]),
        ]
