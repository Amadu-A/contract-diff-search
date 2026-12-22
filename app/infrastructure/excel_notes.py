# app/infrastructure/excel_notes.py
"""Точечное добавление обычных примечаний и листа удалённых значений в копию пакета."""

import posixpath
import re
from zipfile import ZIP_DEFLATED, ZipFile

from lxml import etree
from openpyxl.comments.shape_writer import ShapeWriter

from app.domain.models import DocumentError
from app.infrastructure.excel_report import value_text
from app.infrastructure.xlsx import (
    INVALID,
    MAIN,
    PACKAGE,
    REL,
    SHEET,
    TYPES,
    M,
    Package,
    R,
    relationships,
)

COMMENTS = "application/vnd.openxmlformats-officedocument.spreadsheetml.comments+xml"
VML = "application/vnd.openxmlformats-officedocument.vmlDrawing"


class NotesError(Exception):
    """Отказ только выгрузки XLSX без потери сравнения."""


def literal(node, text):
    """Записывает только текст, включая ведущий знак равенства и буквальные коды Excel."""
    if len(text.encode("utf-16-le")) > 65534:
        raise NotesError("Текст примечания или ячейки превышает ограничение Excel")
    t = etree.SubElement(node, M + "t")
    t.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
    t.text = re.sub(r"_(?=x[0-9a-fA-F]{4}_)", "_x005F_", text)


def attach(package, changes, part, kind, stem, content):
    """Переиспользует существующую связь либо выделяет свободный путь и идентификатор."""
    current = package.one(part, kind) if kind != "worksheet" else None
    if current:
        return current, None
    path = relationships(part)
    if path not in changes:
        changes[path] = (
            package.xml(path)
            if path in package.z.NameToInfo
            else etree.Element("{" + PACKAGE + "}Relationships", nsmap={None: PACKAGE})
        )
    rels = changes[path]
    taken = {r.get("Id") for r in rels}
    i = 1
    while f"rId{i}" in taken:
        i += 1
    rid = f"rId{i}"
    n = 1
    while (name := stem.format(n)) in package.z.NameToInfo or name in changes:
        n += 1
    etree.SubElement(
        rels,
        "{" + PACKAGE + "}Relationship",
        Id=rid,
        Type=REL + "/" + kind,
        Target=posixpath.relpath(name, posixpath.dirname(part)),
    )
    etree.SubElement(
        package.types, "{" + TYPES + "}Override", PartName="/" + name, ContentType=content
    )
    return name, rid


def add_notes(package, changes, part, name, events, checkpoint):
    """Сохраняет прежних авторов, примечания, фигуры и все расширения листа."""
    comments, cid = attach(package, changes, part, "comments", "xl/comments/diff{}.xml", COMMENTS)
    vml, rid = attach(package, changes, part, "vmlDrawing", "xl/drawings/diff{}.vml", VML)
    if rid:
        worksheet = package.xml(part)
        if worksheet.find(M + "legacyDrawing") is not None:
            raise NotesError("Нестандартные связи примечаний Excel")
        drawing = etree.Element(M + "legacyDrawing", nsmap={"r": REL})
        drawing.set(R + "id", rid)
        before = {
            "legacyDrawingHF",
            "picture",
            "oleObjects",
            "controls",
            "webPublishItems",
            "tableParts",
            "extLst",
        }
        pos = next(
            (
                i
                for i, n in enumerate(worksheet)
                if isinstance(n.tag, str) and etree.QName(n).localname in before
            ),
            len(worksheet),
        )
        worksheet.insert(pos, drawing)
        changes[part] = worksheet
    root = etree.Element(M + "comments", nsmap={None: MAIN}) if cid else package.xml(comments)
    authors = etree.SubElement(root, M + "authors") if cid else root.find(M + "authors")
    records = etree.SubElement(root, M + "commentList") if cid else root.find(M + "commentList")
    if authors is None or records is None:
        raise NotesError("Не поддерживается этот формат примечаний")
    author = str(len(authors))
    etree.SubElement(authors, M + "author").text = "Сверка документов"
    existing = {c.get("ref"): c for c in records}
    shapes = etree.Element("xml") if rid else package.xml(vml)
    writer = ShapeWriter([])
    used = {s.get("id") for s in shapes}
    if "_x0000_t202" not in used:
        writer.add_comment_shapetype(shapes)
    idx = 1025
    for i, d in enumerate(events):
        if i % 256 == 0:
            checkpoint("Добавление примечаний Excel")
        addr = d.new.address
        old = (
            f"Было ({d.old.address}) — {value_text(d.old)}"
            if d.old
            else "Было — значения ранее не было"
        )
        message = f"Сверка документов · {name}\n{old}\nСтало ({addr}) — {value_text(d.new)}"
        if addr in existing:
            body = existing[addr].find(M + "text")
            if (
                body is None
                or len(("".join(body.itertext()) + message + "\n\n").encode("utf-16-le")) > 65534
            ):
                raise NotesError("Невозможно безопасно дополнить исходное примечание")
            plain = body.find(M + "t")
            if plain is not None:
                body.remove(plain)
                etree.SubElement(body, M + "r").append(plain)
            literal(etree.SubElement(body, M + "r"), "\n\n" + message)
        else:
            comment = etree.SubElement(records, M + "comment", ref=addr, authorId=author)
            literal(etree.SubElement(comment, M + "text"), message)
            while f"_x0000_s{idx:04d}" in used:
                idx += 1
            writer.add_comment_shape(shapes, idx, addr, 145, 320)
            idx += 1
    changes[comments] = root
    changes[vml] = shapes


def deleted_sheet(package, changes, removed, checkpoint):
    """Дописывает новый лист в конце, сохраняя порядок и индексы исходных вкладок."""
    part, rid = attach(
        package, changes, package.book, "worksheet", "xl/worksheets/deleted{}.xml", SHEET
    )
    sheets = package.workbook.find(M + "sheets")
    used = {s.name.casefold() for s in package.sheets}
    base = "Удалённые значения"
    name = base
    n = 1
    while name.casefold() in used:
        n += 1
        name = f"{base} ({n})"
    item = etree.SubElement(
        sheets, M + "sheet", name=name, sheetId=str(max(int(s.get("sheetId")) for s in sheets) + 1)
    )
    item.set(R + "id", rid)
    changes[package.book] = package.workbook
    sheet = etree.Element(M + "worksheet", nsmap={None: MAIN})
    cols = etree.SubElement(sheet, M + "cols")
    for j, width in enumerate((34, 16, 75), 1):
        etree.SubElement(cols, M + "col", min=str(j), max=str(j), width=str(width), customWidth="1")
    data = etree.SubElement(sheet, M + "sheetData")
    for i, values in enumerate(removed, 1):
        if i % 512 == 0:
            checkpoint("Лист удалённых значений")
        row = etree.SubElement(data, M + "row", r=str(i))
        for letter, value in zip("ABC", values, strict=True):
            cell = etree.SubElement(row, M + "c", r=f"{letter}{i}", t="inlineStr")
            literal(etree.SubElement(cell, M + "is"), value)
    changes[part] = sheet


def annotate(source, target, details, settings, checkpoint):
    """Изменяет только необходимые XML-части копии и проверяет записанный пакет."""
    try:
        with ZipFile(source) as z:
            p = Package(z, settings, checkpoint)
            if any(
                "_xmlsignatures/" in n.lower() or "threadedcomment" in n.lower()
                for n in z.namelist()
            ) or any(
                any(
                    word in t.get("ContentType", "").lower()
                    for word in ("threadedcomment", "digital-signature")
                )
                for t in p.types
            ):
                raise NotesError(
                    "Нельзя добавлять примечания в подписанную книгу или книгу с обсуждениями"
                )
            changes = {}
            removed = [("Лист", "Адрес", "Было")]
            parts = {s.name: s.part for s in p.sheets}
            for meta, events in details:
                checkpoint("Добавление примечаний Excel")
                name = meta["name"]
                notes = [d for d in events if d.new]
                if notes:
                    add_notes(p, changes, parts[name], name, notes, checkpoint)
                removed.extend(
                    (name, d.old.address, value_text(d.old)) for d in events if not d.new
                )
            if len(removed) > 1:
                deleted_sheet(p, changes, removed, checkpoint)
            if changes:
                changes["[Content_Types].xml"] = p.types
            with ZipFile(target, "w", compression=ZIP_DEFLATED) as out:
                for i, key in enumerate(dict.fromkeys([*z.namelist(), *changes])):
                    if i % 20 == 0:
                        checkpoint("Запись Excel")
                    data = (
                        etree.tostring(
                            changes[key], encoding="UTF-8", xml_declaration=True, standalone=True
                        )
                        if key in changes
                        else p.read(key)
                    )
                    out.writestr(key, data)
        with ZipFile(target) as copy:
            if copy.testzip():
                raise NotesError("Повреждение копии Excel")
            saved = Package(copy, settings, checkpoint)
            for sheet in saved.sheets:
                for kind in ("comments", "vmlDrawing"):
                    path = saved.one(sheet.part, kind)
                    if path:
                        saved.xml(path)
    except INVALID as exc:
        raise NotesError("Невозможно безопасно сохранить примечания этой книги") from exc
    except DocumentError as exc:
        if "XLSX" not in str(exc):
            raise
        raise NotesError("Копия с примечаниями превышает допустимый объём XLSX") from exc
