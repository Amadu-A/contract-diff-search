# app/domain/spreadsheet.py
"""Разреженная книга и обратимое сопоставление внутри строго одноимённого листа."""

from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal
from itertools import pairwise
from time import monotonic

from app.domain.models import DocumentError


def column_name(number: int) -> str:
    """Возвращает буквенную часть адреса в системе A1."""
    letters = ""
    while number:
        number, remainder = divmod(number - 1, 26)
        letters = chr(65 + remainder) + letters
    return letters


@dataclass(frozen=True, slots=True)
class Cell:
    """Исходный текст, точный логический тип и независимый кэш формулы."""

    row: int
    col: int
    type: str
    value: str
    style: int = 0
    cache_type: str | None = None
    cache: str | None = None
    display: str = ""

    @property
    def address(self) -> str:
        """Адрес реальной ячейки, включая якорь объединения."""
        return column_name(self.col) + str(self.row)

    @property
    def key(self) -> tuple:
        """Значение без форматирования и без преобразования текстовых чисел."""
        return self.type, Decimal(self.value) if self.type == "number" else self.value

    def public(self) -> dict:
        """Отделяет сохранённый результат от самой формулы."""
        item = dict(
            address=self.address,
            row=self.row,
            col=self.col,
            type=self.type,
            value=self.value,
            display=self.display or self.value,
        )
        if self.type == "formula":
            item.update(formula=self.value, cache_type=self.cache_type, cache=self.cache)
        return item


@dataclass
class Sheet:
    """Логические ячейки и разреженная геометрия листа для просмотра."""

    name: str
    state: str = "visible"
    cells: dict[str, Cell] = field(default_factory=dict)
    merges: list[tuple[int, int, int, int]] = field(default_factory=list)
    rows: dict[int, dict] = field(default_factory=dict)
    columns: list[dict] = field(default_factory=list)
    styles: dict[int, dict] = field(default_factory=dict)
    pictures: list[dict] = field(default_factory=list)
    part: str = ""


@dataclass
class Change:
    """Один атомарный факт с возможными несколькими причинами."""

    old: Cell | None
    new: Cell | None
    reasons: list[str]
    group: str = ""
    label: str = ""
    identifier: str = ""

    @property
    def kind(self) -> str:
        """Определяет тип по наличию сторон."""
        return "added" if self.old is None else "removed" if self.new is None else "changed"

    def public(self) -> dict:
        """Проецирует факт без геометрии, файлов и внутренних индексов."""
        return dict(
            kind=self.kind,
            old=self.old and self.old.public(),
            new=self.new and self.new.public(),
            reasons=self.reasons,
            group=self.group,
            label=self.label,
            identifier=self.identifier,
        )


@dataclass
class SheetComparison:
    """Полное соответствие ячеек и выбранный режим одного листа."""

    mode: str = "aligned"
    reason: str = ""
    equal_pairs: list[tuple[str, str]] = field(default_factory=list)
    differences: list[Change] = field(default_factory=list)
    rows: dict[int, int] = field(default_factory=dict)
    columns: dict[int, int] = field(default_factory=dict)
    structure: list[dict] = field(default_factory=list)


@dataclass
class SpreadsheetResult:
    """Безопасная сводка задания. Значения и соответствия остаются в индексе."""

    documents: dict
    sheets: list[dict]
    statistics: dict
    exports: dict
    comparison_type: str = "spreadsheet"


class AlignmentError(Exception):
    """Только локальный отказ стратегии выравнивания допускает координатный проход."""


def reasons(a: Cell, b: Cell) -> list[str]:
    """Сравнивает все доступные признаки без вычисления формул."""
    changes = []
    if a.type != b.type:
        return ["Изменился тип ячейки"]
    if a.key != b.key:
        if a.type == "formula":
            changes.append("Изменилась формула")
        elif a.type == "text" and "".join(a.value.split()) == "".join(b.value.split()):
            changes.append("Изменились пробелы или переносы строк")
        else:
            changes.append("Изменилось значение")
    if a.cache_type and b.cache_type:
        left = Decimal(a.cache) if a.cache_type == "number" else a.cache
        right = Decimal(b.cache) if b.cache_type == "number" else b.cache
        if a.cache_type != b.cache_type or left != right:
            changes.append("Изменился сохранённый результат")
    return changes


def _rows(sheet: Sheet) -> dict:
    """Индексирует только заполненные позиции независимо от порядка XML."""
    rows = defaultdict(dict)
    for cell in sorted(sheet.cells.values(), key=lambda c: (c.row, c.col)):
        rows[cell.row][cell.col] = cell
    return dict(rows)


def _unique(rows, tick):
    """Убирает повторяющиеся опоры, оставляет уникальные значения и соседние пары."""
    index = {}
    for row, cells in rows.items():
        tick()
        keys = [c.key for c in cells.values() if c.value.strip()]
        for key in [(v,) for v in keys] + list(pairwise(keys)):
            index[key] = row if key not in index else None
    return index


def _strongest(votes):
    """Выбирает только взаимно лучшие опоры без разрешения ничьих порядком обхода."""
    best = {}
    for (a, b), score in votes.items():
        for key, other in (((0, a), b), ((1, b), a)):
            maximum, _ = best.get(key, (0, None))
            if score >= maximum:
                best[key] = score, other if score > maximum else None
    return dict(sorted((a, b) for a, b in votes if best[0, a][1] == b and best[1, b][1] == a))


def _align_rows(left, right, tick):
    """Связывает монотонные опоры и заполняет промежутки с доказанным смещением."""
    first, second = _unique(left, tick), _unique(right, tick)
    votes = Counter()
    for key, a in first.items():
        b = second.get(key)
        if a and b:
            votes[a, b] += len(key)
    anchors = _strongest(votes)
    if any(x >= y for x, y in pairwise(anchors.values())):
        raise AlignmentError("conflicting_rows")
    if not anchors:
        if (
            left
            and right
            and (
                left.keys() != right.keys()
                or len(left) > 1
                and any(
                    [cell.key for cell in left[r].values()]
                    != [cell.key for cell in right[r].values()]
                    for r in left.keys() & right.keys()
                )
            )
        ):
            raise AlignmentError("no_row_anchors")
        if (
            len(left) > 1
            and left != right
            and len({tuple(c.key for c in cells.values()) for cells in left.values()}) < len(left)
        ):
            raise AlignmentError("repeated_rows")
        return {r: r for r in left.keys() & right.keys()}
    result = dict(anchors)
    a_rows, b_rows = list(left), list(right)
    i = j = 0
    previous = None
    for a, b in [*anchors.items(), (None, None)]:
        start_i, start_j = i, j
        while i < len(a_rows) and (a is None or a_rows[i] < a):
            i += 1
        while j < len(b_rows) and (b is None or b_rows[j] < b):
            j += 1
        old_gap, new_gap = a_rows[start_i:i], b_rows[start_j:j]
        following = b - a if a else None
        if old_gap and new_gap:
            offsets = {v for v in (previous, following) if v is not None}
            if len(offsets) == 1:
                shift = offsets.pop()
                current = set(new_gap)
                result.update((r, r + shift) for r in old_gap if r + shift in current)
                if len(old_gap) != len(new_gap) and any(
                    tuple(c.key for c in left[x].values()) == tuple(c.key for c in left[y].values())
                    for x, y in pairwise(old_gap)
                ):
                    raise AlignmentError("ambiguous_gap")
            elif len(old_gap) == len(new_gap):
                result.update(zip(old_gap, new_gap, strict=True))
            else:
                raise AlignmentError("ambiguous_gap")
        previous = following
        i += 1
        j += 1
    # При полной замене многопольной записи одного смещения недостаточно.
    for a, b in list(result.items()):
        if (
            a not in anchors
            and min(len(left[a]), len(right[b])) > 1
            and not ({c.key for c in left[a].values()} & {c.key for c in right[b].values()})
        ):
            del result[a]
    return dict(sorted(result.items()))


def _row_keys(cells):
    """Оставляет значения с однозначным положением внутри уже связанной строки."""
    positions = {}
    for col, cell in cells.items():
        positions[cell.key] = col if cell.key not in positions else None
    return positions


def _align_columns(left, right, rows, tick):
    """Опирается на совпадения по нескольким строкам и форму заполнения полей."""
    votes = Counter()
    old_columns, new_columns = defaultdict(set), defaultdict(set)
    for a, b in rows.items():
        tick()
        x, y = _row_keys(left[a]), _row_keys(right[b])
        for key, col in x.items():
            if col and y.get(key):
                votes[col, y[key]] += 1
        for col in left[a]:
            old_columns[col].add(a)
        for col in right[b]:
            new_columns[col].add(a)
    columns = _strongest({pair: n for pair, n in votes.items() if n >= 2 or pair[0] == pair[1]})
    used = set(columns.values())
    for col in sorted(old_columns.keys() & new_columns.keys()):
        if col in columns or col in used:
            continue
        old, new = old_columns[col], new_columns[col]
        # Редкие служебные поля и новый массовый столбец без общих значений
        # не образуют пару только из-за совпадения буквы колонки.
        start = min(old)
        header = (
            start == min(new)
            and col - 1 in left[start]
            and col - 1 in right[rows[start]]
            and left[start][col - 1].key == right[rows[start]][col - 1].key
        )
        if old & new and (
            header or votes[col, col] or 2 * len(old & new) >= max(len(old), len(new))
        ):
            columns[col] = col
    return dict(sorted(columns.items()))


def align_sheet(left, right, tick):
    """Предлагает связи адресов, не меняя логические значения сравнения."""
    rows = _align_rows(left, right, tick)
    cols = _align_columns(left, right, rows, tick)
    pairs = {}
    linked = set(cols.values())
    for a, b in rows.items():
        tick()
        x, y = left[a], right[b]
        local = {c: cols[c] for c in x if c in cols and cols[c] in y}
        old, new = _row_keys(x), _row_keys(y)
        occupied = set(local.values())
        for key, c in old.items():
            k = new.get(key)
            if not c or not k or c in local or k in occupied:
                continue
            if len(x) == len(y) == 1 or c == k or (local and c not in cols and k not in linked):
                local[c] = k
                occupied.add(k)
        pairs.update((x[c].address, y[k].address) for c, k in local.items())
    return rows, cols, pairs


def _facts(old, new, left, right, rows, cols, pairs, mode, reason, check):
    """Контролирует однократное покрытие обеих сторон до публикации фактов."""
    used = set(pairs.values())
    if (
        len(used) != len(pairs)
        or not used <= new.cells.keys()
        or not pairs.keys() <= old.cells.keys()
        or len(set(rows.values())) != len(rows)
        or len(set(cols.values())) != len(cols)
    ):
        raise AlignmentError("collision")
    result = SheetComparison(mode, reason, rows=rows, columns=cols)
    groups = {}
    for side, source, target, linked, mapped in (
        ("old", left, right, set(rows), set(cols)),
        ("new", right, left, set(rows.values()), set(cols.values())),
    ):
        kind = "removed" if side == "old" else "added"
        for row, cells in source.items():
            check()
            context = []
            for col, cell in cells.items():
                if side == "new" and cell.address in used:
                    continue
                if side == "old" and cell.address in pairs:
                    other = new.cells[pairs[cell.address]]
                    if rows.get(row) != other.row:
                        raise AlignmentError("row_mismatch")
                    why = reasons(cell, other)
                    if not why:
                        result.equal_pairs.append((cell.address, other.address))
                        if cell.value.strip() and cell.type in {"text", "number"}:
                            context.append(cell.value)
                        continue
                    event = Change(cell, other, why)
                    if context:
                        event.label = context[-1]
                    if len(context) > 1:
                        event.identifier = context[-2]
                else:
                    event = (
                        Change(cell, None, ["Удалено"])
                        if side == "old"
                        else Change(None, cell, ["Добавлено"])
                    )
                    axis = "row" if row not in linked else "column" if col not in mapped else ""
                    if mode == "aligned" and axis and target:
                        index = row if axis == "row" else col
                        event.group = f"{kind}-{axis}-{index}"
                        group = groups.setdefault(
                            event.group,
                            dict(id=event.group, kind=kind, axis=axis, index=index, count=0),
                        )
                        group["count"] += 1
                result.differences.append(event)
    result.structure = list(groups.values())
    result.differences.sort(
        key=lambda d: (
            {"changed": 0, "added": 1, "removed": 2}[d.kind],
            (d.old or d.new).row,
            (d.old or d.new).col,
        )
    )
    for side, book in (("old", old), ("new", new)):
        if len(result.equal_pairs) + sum(
            getattr(d, side) is not None for d in result.differences
        ) != len(book.cells):
            raise AlignmentError("incomplete")
    return result


def compare_sheets(
    old: Sheet,
    new: Sheet,
    checkpoint: Callable[[], None] = lambda: None,
    *,
    align=align_sheet,
    budget=5.0,
):
    """При отказе локального выравнивания заново строит весь лист по координатам."""
    if old.name != new.name:
        raise DocumentError("Для сравнения нужны одноимённые листы")
    left, right = _rows(old), _rows(new)
    deadline = monotonic() + budget
    steps = 0

    def check():
        """Проверяет глобальную отмену вне логики локального отказа."""
        nonlocal steps
        steps += 1
        if steps % 256 == 1:
            checkpoint()

    def tick():
        """Ограничивает только стоимость выравнивания."""
        check()
        if monotonic() > deadline:
            raise AlignmentError("time_budget")

    try:
        rows, cols, pairs = align(left, right, tick)
        tick()
        return _facts(old, new, left, right, rows, cols, pairs, "aligned", "", check)
    except AlignmentError as exc:
        reason = str(exc)
    rows = {r: r for r in sorted(left.keys() & right.keys())}
    pairs = {k: k for k in old.cells.keys() & new.cells.keys()}
    return _facts(old, new, left, right, rows, {}, pairs, "coordinate", reason, check)
