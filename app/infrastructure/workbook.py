# app/infrastructure/workbook.py
"""Сборка результата Excel и неизменяемого индекса в каталоге одного задания."""

import json
import logging
import sqlite3
from bisect import bisect_left
from collections import Counter
from contextlib import closing
from itertools import chain

from app.domain.models import DocumentError
from app.domain.spreadsheet import Sheet, SpreadsheetResult, compare_sheets
from app.infrastructure.xlsx import read_book

SCHEMA = """
CREATE TABLE cells(sheet TEXT, side TEXT, r INTEGER,c INTEGER, payload TEXT, search TEXT,
    PRIMARY KEY(sheet,side,r,c)) WITHOUT ROWID;
CREATE TABLE events(seq INTEGER PRIMARY KEY, id TEXT UNIQUE, sheet TEXT, kind TEXT, payload TEXT, search TEXT);
CREATE INDEX sheet_events ON events(sheet,kind,seq);
CREATE TABLE spans(sheet TEXT, side TEXT, r INTEGER,c INTEGER,b INTEGER,d INTEGER);
CREATE INDEX span_window ON spans(sheet,side,r);
CREATE TABLE axes(sheet TEXT, side TEXT, axis TEXT, position INTEGER, target INTEGER, size TEXT,
    PRIMARY KEY(sheet,side,axis,position)) WITHOUT ROWID;
CREATE TABLE widths(sheet TEXT,side TEXT,first_col INTEGER,last_col INTEGER,width REAL,hidden INTEGER,
    PRIMARY KEY(sheet,side,first_col)) WITHOUT ROWID;
CREATE TABLE images(sheet TEXT, side TEXT,r INTEGER,c INTEGER,b INTEGER,d INTEGER,payload TEXT);
CREATE TABLE groups(sheet TEXT, payload TEXT);
"""


def encode(value):
    """Сохраняет точный текст в локальной базе."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def searchable(cell):
    """Формирует только поисковое представление, не влияющее на сравнение."""
    return " ".join((cell.address, cell.value, cell.cache or "")).casefold()


def metadata(sheet):
    """Определяет рабочую область по содержимому без доверия к dimensions."""
    if sheet is None:
        return None
    return dict(
        state=sheet.state,
        nonempty=len(sheet.cells),
        rows=max(
            chain((cell.row for cell in sheet.cells.values()), (m[2] for m in sheet.merges)),
            default=1,
        ),
        columns=max(
            chain((cell.col for cell in sheet.cells.values()), (m[3] for m in sheet.merges)),
            default=1,
        ),
    )


def index_sheet(db, sid, old, new, result, checkpoint):
    """Связывает реальные координаты с результатами, сохраняя оба направления навигации."""
    links = {"old": {}, "new": {}}
    maps = {}
    for key, axis in (("row", result.rows), ("col", result.columns)):
        maps["old", key] = (sorted(axis), axis)
        maps["new", key] = (sorted(axis.values()), {v: k for k, v in axis.items()})
    for i, change in enumerate(result.differences, 1):
        if i % 500 == 1:
            checkpoint("Подготовка индекса Excel")
        identifier = f"{sid}-{i}"
        item = dict(id=identifier, sheet_id=sid, sheet_name=old.name, **change.public())
        if not (change.old and change.new):
            # Это ориентир прокрутки, а не ячейка отсутствующей стороны.
            source = "old" if change.old else "new"
            position = {}
            for key, maximum in (("row", 1048576), ("col", 16384)):
                value = getattr(change.old or change.new, key)
                keys, mapping = maps[source, key]
                index = bisect_left(keys, value)
                anchors = keys[max(0, index - 1) : index + 1]
                if anchors:
                    closest = min(anchors, key=lambda k: abs(value - k))
                    value += mapping[closest] - closest
                position[key] = min(maximum, max(1, value))
            item["insertion"] = position
        search = [old.name, change.label, change.identifier]
        for side, cell in (("old", change.old), ("new", change.new)):
            if cell:
                links[side][cell.address] = (identifier, change.kind)
                search.append(searchable(cell))
        db.execute(
            "INSERT INTO events(id,sheet,kind,payload,search) VALUES(?,?,?,?,?)",
            (identifier, sid, change.kind, encode(item), " ".join(search).casefold()),
        )
    for group in result.structure:
        db.execute("INSERT INTO groups VALUES(?,?)", (sid, encode(group)))
    for side, sheet in (("old", old), ("new", new)):
        for i, cell in enumerate(sheet.cells.values()):
            if i % 1000 == 0:
                checkpoint("Подготовка индекса Excel")
            item = cell.public()
            item["style"] = sheet.styles.get(cell.style, {})
            if cell.address in links[side]:
                item["difference_id"], item["kind"] = links[side][cell.address]
            db.execute(
                "INSERT INTO cells VALUES(?,?,?,?,?,?)",
                (sid, side, cell.row, cell.col, encode(item), searchable(cell)),
            )
        db.executemany(
            "INSERT INTO spans VALUES(?,?,?,?,?,?)", ((sid, side, *m) for m in sheet.merges)
        )
        for pic in sheet.pictures:
            r, c = pic["from"][:2]
            b, d = pic.get("to", (r + int(pic["height"] / 8), c + int(pic["width"] / 8)))[:2]
            db.execute(
                "INSERT INTO images VALUES(?,?,?,?,?,?,?)", (sid, side, r, c, b, d, encode(pic))
            )
        db.executemany(
            "INSERT INTO widths VALUES(?,?,?,?,?,?)",
            (
                (sid, side, col["start"], col["end"], col["width"], col["hidden"])
                for col in sheet.columns
            ),
        )
        for axis, mapping, metrics in (
            ("rows", result.rows, sheet.rows),
            ("columns", result.columns, {}),
        ):
            if side == "new":
                mapping = {b: a for a, b in mapping.items()}
            db.executemany(
                "INSERT INTO axes VALUES(?,?,?,?,?,?)",
                (
                    (sid, side, axis, p, mapping.get(p), encode(metrics.get(p)))
                    for p in mapping.keys() | metrics.keys()
                ),
            )


def connect(directory):
    """Запрещает случайное создание пустого индекса при утрате файла."""
    return closing(
        sqlite3.connect(
            (directory / "workbook.sqlite3").as_uri() + "?mode=ro&immutable=1", uri=True
        )
    )


class WorkbookProcessor:
    """Реализует порт сравнения книг и запросов подготовленных окон."""

    def __init__(self, settings):
        """Получает единые ограничения при сборке приложения."""
        self.settings = settings

    def process(self, job, directory, checkpoint):
        """Публикует готовые файлы по отдельности до выдачи итоговой сводки."""
        from app.infrastructure.excel_notes import NotesError, annotate
        from app.infrastructure.excel_report import render_excel

        books = {
            side: {
                s.name: s for s in read_book(directory / f"{side}.xlsx", self.settings, checkpoint)
            }
            for side in ("old", "new")
        }
        docs = {
            side: dict(name=getattr(job, side + "_name"), format="xlsx", sheets=len(book))
            for side, book in books.items()
        }
        sheets = []
        details = []
        total = Counter(changed=0, added=0, removed=0, total=0, equal=0)
        index = directory / "workbook.tmp"
        index.unlink(missing_ok=True)
        names = dict.fromkeys(chain(*books.values()))
        with closing(sqlite3.connect(index)) as db:
            db.executescript(SCHEMA)
            for i, name in enumerate(names, 1):
                sid = f"s{i}"
                stage = f"Сравнение листов Excel · {i} из {len(names)}"
                checkpoint(stage)
                old, new = (book.get(name) for book in books.values())
                a, b = old or Sheet(name), new or Sheet(name)
                result = compare_sheets(
                    a,
                    b,
                    lambda stage=stage: checkpoint(stage),
                    budget=self.settings.excel_align_seconds,
                )
                if result.reason:
                    logging.getLogger(__name__).warning(
                        "excel_coordinate", extra={"job_id": job.id, "error_kind": result.reason}
                    )
                action = "added" if old is None else "removed" if new is None else ""
                if action:
                    result.structure.append(
                        dict(axis="sheet", kind=action, count=len(result.differences))
                    )
                counts = Counter(c.kind for c in result.differences)
                counts.update(
                    total=len(result.differences),
                    equal=len(result.equal_pairs),
                    changed=0,
                    added=0,
                    removed=0,
                )
                total.update(counts)
                meta = dict(
                    id=sid,
                    name=name,
                    mode=result.mode,
                    reason=result.reason,
                    action=action,
                    old=metadata(old),
                    new=metadata(new),
                    counts=dict(counts),
                    groups=len(result.structure),
                )
                sheets.append(meta)
                details.append((meta, result.differences))
                index_sheet(db, sid, a, b, result, checkpoint)
            db.commit()
        checkpoint("Сохранение индекса Excel")
        index.replace(directory / "workbook.sqlite3")
        total.update(
            sheets=len(sheets),
            affected=sum(bool(s["action"] or s["counts"]["total"]) for s in sheets),
        )
        checkpoint("Формирование PDF")
        pdf = directory / "report.tmp"
        render_excel(pdf, docs, total, details, checkpoint)
        checkpoint("Сохранение PDF")
        pdf.replace(directory / "report.pdf")
        exports = {"pdf": {"available": True}, "xlsx": {"available": True}}
        path = directory / "notes.tmp"
        checkpoint("Добавление примечаний Excel")
        try:
            annotate(directory / "new.xlsx", path, details, self.settings, checkpoint)
            checkpoint("Сохранение Excel")
            path.replace(directory / "annotated.xlsx")
        except NotesError as exc:
            exports["xlsx"] = dict(available=False, reason=str(exc))
        finally:
            path.unlink(missing_ok=True)
        return SpreadsheetResult(docs, sheets, dict(total), exports)

    def items(
        self, directory, *, sheet_id="", kind="", q="", offset=0, limit=200, side="", item_id=""
    ):
        """Строит страницы по стабильному порядку без поиска по разметке."""
        with connect(directory) as db:
            if item_id:
                row = db.execute("SELECT payload FROM events WHERE id=?", (item_id,)).fetchone()
                if not row:
                    raise DocumentError("Изменение не найдено", status_code=404)
                return json.loads(row[0])
            sql = " FROM cells WHERE side=?" if side else " FROM events WHERE 1"
            args = [side] if side else []
            for field, value in (("sheet", sheet_id), ("kind", kind)):
                if value:
                    sql += f" AND {field}=?"
                    args.append(value)
            if q:
                sql += " AND instr(search,?)>0"
                args.append(q.casefold())
            total = db.execute("SELECT COUNT(*)" + sql, args).fetchone()[0]
            sql += " ORDER BY r,c" if side else " ORDER BY seq"
            values = db.execute(
                "SELECT payload" + sql + " LIMIT ? OFFSET ?", (*args, limit, offset)
            )
            return dict(total=total, offset=offset, items=[json.loads(row[0]) for row in values])

    def preview(self, directory, sheet_id, side, row_start, row_count, col_start, col_count):
        """Включает якоря пересекающих окно объединений даже за границей окна."""
        r, c = row_start, col_start
        b, d = r + row_count - 1, c + col_count - 1
        args = (sheet_id, side)
        where = " WHERE sheet=? AND side=? AND r<=? AND c<=? AND b>=? AND d>=?"
        with connect(directory) as db:
            spans = db.execute("SELECT r,c,b,d FROM spans" + where, (*args, b, d, r, c)).fetchall()
            pics = db.execute("SELECT payload FROM images" + where, (*args, b, d, r, c)).fetchall()
            cells = [
                json.loads(x[0])
                for x in db.execute(
                    "SELECT payload FROM cells WHERE sheet=? AND side=? AND r BETWEEN ? AND ? AND c BETWEEN ? AND ?",
                    (*args, r, b, c, d),
                )
            ]
            for top, left, _, _ in spans:
                if top < r or left < c:
                    anchor = db.execute(
                        "SELECT payload FROM cells WHERE sheet=? AND side=? AND r=? AND c=?",
                        (*args, top, left),
                    ).fetchone()
                    if anchor:
                        cells.append(json.loads(anchor[0]))
            axes = {}
            for axis, lo, hi in (("rows", r, b), ("columns", c, d)):
                rows = db.execute(
                    "SELECT position,target,size FROM axes WHERE sheet=? AND side=? AND axis=? AND position BETWEEN ? AND ?",
                    (*args, axis, lo, hi),
                )
                axes[axis] = {p: dict(target=t, **(json.loads(size) or {})) for p, t, size in rows}
            intervals = db.execute(
                "SELECT first_col,last_col,width,hidden FROM widths WHERE sheet=? AND side=? AND first_col<=? AND last_col>=?",
                (*args, d, c),
            )
            for start, end, width, hidden in intervals:
                for pos in range(max(start, c), min(end, d) + 1):
                    axes["columns"].setdefault(pos, {}).update(width=width, hidden=bool(hidden))
            return dict(
                sheet_id=sheet_id,
                side=side,
                row_start=r,
                col_start=c,
                row_count=row_count,
                col_count=col_count,
                cells=cells,
                merges=spans,
                pictures=[json.loads(x[0]) for x in pics],
                **axes,
            )
