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


def test_conflicting_headers():
    """Запрещает навязывать двум таблицам с разным порядком полей одно соответствие."""
    a = sheet(
        ("Номер", "Тон", "Вес"),
        ("X", "алый", "пуд"),
        ("Y", "синий", "грамм"),
        (),
        ("Заказ", "Модель", "Тираж"),
        ("Z", "малая", "сто"),
        ("T", "большая", "пять"),
    )
    b = sheet(
        ("Номер", "Тон", "Вес"),
        ("X", "алый", "пуд"),
        ("Y", "синий", "грамм"),
        (),
        ("Заказ", "Тираж", "Модель"),
        ("Z", "сто", "малая"),
        ("T", "пять", "большая"),
    )
    for source, target in ((a, b), (b, a)):
        result = compare_sheets(source, target)
        assert (result.mode, result.reason) == ("coordinate", "conflicting_headers")
        changed = {f"{c}{r}" for c in "BC" for r in range(5, 8)}
        assert {(d.old.address, d.new.address) for d in result.differences} == {
            (k, k) for k in changed
        }


def test_ambiguous_text_without_identifier():
    """Без независимых опор конфликт порядка и текста не скрывает правки данных."""
    a = sheet(("Канал", "Выход"), ("тепло", "свет"), ("земля", "небо"), ("град", "дождь"))
    b = sheet(("Канал", "Выход"), ("свет", "тепло"), ("небо", "земля"), ("дождь", "град"))
    for source, target in ((a, b), (b, a)):
        result = compare_sheets(source, target)
        assert result.mode == "coordinate"
        assert len(result.differences) == 6
        assert all(d.old.row > 1 and d.old.address == d.new.address for d in result.differences)


def test_no_headings():
    """Проверяет перенос данных без заголовков, когда первая запись состоит из чисел."""
    cells = [Cell(i, j, "number", str(i * 100 + j)) for i in range(4, 9) for j in range(3, 6)]
    moved = [replace(c, col=8 - c.col) for c in cells]
    a = Sheet("Отсчёты", cells={c.address: c for c in cells})
    b = Sheet("Отсчёты", cells={c.address: c for c in moved})
    for source, target in ((a, b), (b, a)):
        result = compare_sheets(source, target)
        assert result.mode == "aligned" and not result.differences
        assert result.columns == {3: 5, 4: 4, 5: 3}
        assert len(result.equal_pairs) == len(cells)


def test_sparse_fields_under_header():
    """Вставка не меняет связь поля, первые записи которого ещё не заполнены."""
    a = sheet(("Объект", "Вместимость"), ("Луг",), ("Бор",), ("Лес",), ("Вяз", "сорок"))
    b = sheet(
        ("Объект", "Цвет", "Вместимость"),
        ("Луг",),
        ("Бор",),
        ("Лес",),
        ("Вяз", "серый", "двадцать"),
    )
    for source, target, step in ((a, b, 1), (b, a, -1)):
        result = compare_sheets(source, target)
        assert result.mode == "aligned"
        assert ("B1", "C1")[::step] in result.equal_pairs
        assert {(d.old and d.old.address, d.new and d.new.address) for d in result.differences} == {
            pair[::step] for pair in [(None, "B1"), (None, "B5"), ("B5", "C5")]
        }
