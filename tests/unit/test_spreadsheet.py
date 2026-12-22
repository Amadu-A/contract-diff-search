# tests/unit/test_spreadsheet.py
"""Значения, неопределённые опоры и полнота резервной стратегии."""

from dataclasses import replace

import pytest

from app.domain.models import Cancelled, DocumentError
from app.domain.spreadsheet import Cell, Sheet, compare_sheets, reasons
from app.infrastructure.excel_report import addresses, groups


def sheet(*values, name="Лист"):
    """Строит строки с контролируемой идентичностью и без файлового адаптера."""
    cells = [
        Cell(r, c, "text", v)
        for r, row in enumerate(values, 1)
        for c, v in enumerate(row, 1)
        if v is not None
    ]
    return Sheet(name, cells={c.address: c for c in cells})


def test_exact_types_and_cache():
    """Отделяет кэш, выражение, тип, пробелы, ошибки и форматирование."""
    x = Cell(1, 1, "formula", "=A2", cache_type="number", cache="0")
    assert not reasons(x, replace(x, cache="0.00", style=7))
    assert not reasons(x, replace(x, cache_type=None, cache=None))
    assert reasons(x, replace(x, cache_type="text", cache="")) == [
        "Изменился сохранённый результат"
    ]
    assert reasons(x, replace(x, value="=1-1")) == ["Изменилась формула"]
    assert len(reasons(x, replace(x, value="=1", cache="1"))) == 2
    zero = Cell(1, 1, "number", "0")
    assert not reasons(zero, replace(zero, value="0.00000"))
    for kind, value in (
        ("text", "0"),
        ("boolean", "FALSE"),
        ("error", "#N/A"),
        ("number", "1E-50"),
    ):
        assert reasons(zero, replace(zero, type=kind, value=value))
    text = Cell(1, 1, "text", "z")
    for value in ("Z", " z", "z ", "z\n", "z\t", "z\u00a0"):
        assert reasons(text, replace(text, value=value))
    assert compare_sheets(sheet((" ",)), sheet((None,))).differences[0].kind == "removed"


def test_local_conflicts_and_budget():
    """Не допускает склеивания одинаковых строк другого листа или повторного адреса."""
    old = sheet(("P",), ("Q",), ("A",))
    new = sheet(("Q",), ("P",), ("A",))
    repeat = sheet(("-",), ("-",), ("-",))
    short = sheet(("-",), ("-",))
    for a, b, kwargs in [
        (old, new, {}),
        (repeat, short, {}),
        (old, new, {"budget": 0}),
        (old, new, {"align": lambda *_: ({1: 1, 2: 2}, {1: 1}, {"A1": "A1", "A2": "A1"})}),
    ]:
        actual = compare_sheets(a, b, **kwargs)
        assert actual.mode == "coordinate" and actual.reason
        assert {(d.old or d.new).address for d in actual.differences} == {
            key for key in a.cells.keys() | b.cells.keys() if a.cells.get(key) != b.cells.get(key)
        }
        assert all(
            not d.old or not d.new or d.old.address == d.new.address for d in actual.differences
        )
    with pytest.raises(DocumentError):
        compare_sheets(old, replace(old, name="Лист "))
    with pytest.raises(Cancelled):
        compare_sheets(old, new, lambda: (_ for _ in ()).throw(Cancelled()))


def test_repeated_values_and_intervals():
    """Разделяет замену и пропуск в группе, не объединяет колонки и листы."""
    a = sheet(*[(str(i),) for i in range(10)])
    b = sheet(*[(str(i), "a" if i != 4 else "b", None if i == 6 else "a") for i in range(10)])
    r = compare_sheets(a, b)
    batches = list(groups(r.differences, "added"))
    assert [addresses(g) for g in batches] == ["B1:B4, B6:B10", "C1:C6, C8:C10", "B5"]
    assert sum(map(len, batches)) == len(r.differences) == 19
    assert sum(g["count"] for g in r.structure) == 19
    assert compare_sheets(a, replace(b, cells=dict(reversed(list(b.cells.items()))))) == r
    assert not compare_sheets(a, a).differences
    assert not compare_sheets(sheet(("Title", None)), sheet((None, "Title"))).differences
