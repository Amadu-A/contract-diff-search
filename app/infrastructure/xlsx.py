# app/infrastructure/xlsx.py
"""Ограниченное чтение частей XLSX без вычислений, распаковки на диск и внешних связей."""

import base64
import io
import posixpath
import stat
from bisect import bisect_left, bisect_right, insort
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_FLOOR, Decimal, InvalidOperation
from heapq import heappop, heappush
from urllib.parse import unquote
from zipfile import BadZipFile, ZipFile
from zlib import error as ZlibError

from lxml import etree
from openpyxl.formula.tokenizer import TokenizerError
from openpyxl.formula.translate import Translator, TranslatorError
from openpyxl.styles.numbers import BUILTIN_FORMATS, is_date_format, is_timedelta_format
from openpyxl.utils.cell import coordinate_to_tuple, range_boundaries
from openpyxl.utils.escape import unescape
from PIL import Image, UnidentifiedImageError

from app.domain.models import DocumentError
from app.domain.spreadsheet import Cell, Sheet, column_name

MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PACKAGE = "http://schemas.openxmlformats.org/package/2006/relationships"
TYPES = "http://schemas.openxmlformats.org/package/2006/content-types"
M = "{" + MAIN + "}"
R = "{" + REL + "}"
BOOK = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"
SHEET = "application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"
INVALID = (
    BadZipFile,
    etree.XMLSyntaxError,
    KeyError,
    IndexError,
    ValueError,
    TypeError,
    InvalidOperation,
    OverflowError,
    NotImplementedError,
    EOFError,
    ZlibError,
    TranslatorError,
    TokenizerError,
    Image.DecompressionBombError,
)


def require(condition):
    """Сообщает о нарушенном формате без передачи значений из файла в журнал."""
    if not condition:
        raise DocumentError("Некорректная структура книги XLSX или превышен лимит чтения")


def relationships(part):
    """Вычисляет путь к связям произвольной части пакета."""
    return posixpath.join(posixpath.dirname(part), "_rels", posixpath.basename(part) + ".rels")


def internal(part, target):
    """Разрешает относительные связи только в пределах пакета."""
    value = unquote(target)
    require(value and "\\" not in value and ":" not in value and not value.startswith("//"))
    name = posixpath.normpath(
        posixpath.join(
            posixpath.dirname(part), value.lstrip("/") if not value.startswith("/") else value
        )
    )
    if value.startswith("/"):
        require(".." not in value.split("/"))
    require(name != ".." and not name.startswith("../"))
    return name.lstrip("/")


class Package:
    """Читает проверенные внутренние связи и ограничивает размер каждой части."""

    def __init__(self, z, settings, checkpoint=lambda stage: None):
        """Проверяет центральный каталог и типы главных частей без доверия к расширению."""
        self.z = z
        self.settings = settings
        self.checkpoint = checkpoint
        self.limit = settings.max_xml_mb * 1024**2
        infos = z.infolist()
        require(
            len(infos) <= 10000
            and sum(i.file_size for i in infos) <= settings.max_unpacked_mb * 1024**2
        )
        names = set()
        for i in infos:
            name = unquote(i.filename).casefold()
            require(
                name not in names
                and not i.flag_bits & 1
                and not stat.S_ISLNK(i.external_attr >> 16)
                and name.rstrip("/") == posixpath.normpath(name)
                and not name.startswith("/")
                and ".." not in name.split("/")
                and ":" not in name
                and "\\" not in name
                and "\0" not in i.orig_filename
                and "vbaproject" not in name
                and i.file_size <= min(self.limit, max(1, i.compress_size) * 500)
            )
            names.add(name)
        self.types = self.xml("[Content_Types].xml")
        content = {}
        for node in self.types:
            mime = node.get("ContentType", "")
            require(
                not any(
                    k in mime.lower()
                    for k in ("macroenabled", "vbaproject", "macrosheet", "activex", "oleobject")
                )
            )
            if node.get("PartName"):
                key = unquote(node.get("PartName")).lstrip("/")
                require(key not in content)
                content[key] = mime
        self.book = self.one("", "officeDocument")
        require(content[self.book] == BOOK)
        self.workbook = self.xml(self.book)
        props = self.workbook.find(M + "workbookPr")
        self.mac = props is not None and props.get("date1904") in ("true", "1")
        links = self.links(self.book)
        self.sheets = []
        for sheet in self.workbook.iterfind(M + "sheets/" + M + "sheet"):
            kind, part = links[sheet.attrib[R + "id"]]
            require(kind == "worksheet" and content[part] == SHEET and part in z.NameToInfo)
            require(
                len(self.sheets) < settings.excel_max_sheets
                and 1 <= len(sheet.attrib["name"]) <= 31
            )
            self.sheets.append(
                Sheet(sheet.attrib["name"], sheet.get("state", "visible"), part=part)
            )
        require(
            0 < len(self.sheets) <= settings.excel_max_sheets
            and len({s.name for s in self.sheets})
            == len({s.part for s in self.sheets})
            == len(self.sheets)
        )
        self.remaining = dict(
            cells=settings.excel_max_cells,
            chars=settings.excel_max_chars,
            merges=settings.excel_max_merges,
            images=settings.excel_max_images,
            pixels=settings.excel_max_pixels,
            bytes=self.limit,
            rows=settings.excel_max_cells,
            entries=settings.excel_max_cells * 4,
        )

    def spend(self, key, value=1):
        """Считает в том числе повторные ссылки на общие строки и рисунки."""
        self.remaining[key] -= value
        if self.remaining[key] < 0:
            raise DocumentError("Превышен допустимый объём данных XLSX")

    def read(self, name):
        """Проверяет фактическую длину и CRC при чтении ограниченными блоками."""
        result = bytearray()
        with self.z.open(name) as stream:
            while chunk := stream.read(512 * 1024):
                require(len(result) + len(chunk) <= self.limit)
                result.extend(chunk)
                if len(result) % (4 * 1024**2) == 0:
                    self.checkpoint("Чтение Excel")
        require(len(result) == self.z.getinfo(name).file_size)
        return bytes(result)

    def xml(self, name):
        """Запрещает сущности и DTD в том числе при многобайтовых кодировках."""
        data = self.read(name)
        require(b"<!DOCTYPE" not in data.replace(b"\0", b"").upper())
        node = etree.fromstring(
            data,
            etree.XMLParser(
                resolve_entities=False, no_network=True, load_dtd=False, huge_tree=False
            ),
        )
        require(not node.getroottree().docinfo.doctype)
        return node

    def links(self, part):
        """Индексирует внутренние отношения, не разыменовывает внешние."""
        path = relationships(part)
        result = {}
        seen = set()
        if path in self.z.NameToInfo:
            for node in self.xml(path):
                key = node.attrib["Id"]
                require(key not in seen)
                seen.add(key)
                if node.get("TargetMode") != "External":
                    result[key] = (
                        node.attrib["Type"].rsplit("/", 1)[-1],
                        internal(part, node.attrib["Target"]),
                    )
        return result

    def one(self, part, kind):
        """Ищет тип связи без предположений о номере rId."""
        found = [target for rel, target in self.links(part).values() if rel == kind]
        require(len(found) <= 1)
        return found[0] if found else None


def validate_xlsx(path, settings):
    """Отклоняет неподходящие архивы и опасные XML до постановки в очередь."""
    try:
        with ZipFile(path) as z:
            package = Package(z, settings)
            for name in z.namelist():
                if name.lower().endswith((".xml", ".rels", ".vml")):
                    package.xml(name)
                elif not name.endswith("/"):
                    package.read(name)
    except INVALID as exc:
        raise DocumentError("Повреждён файл XLSX или его внутренние связи") from exc


def _text(root):
    """Сохраняет пробелы, переносы и оформленные сегменты без фонетических подсказок."""
    return unescape(
        "".join(t.text or "" for t in root.iterfind(M + "t"))
        + "".join(t.text or "" for t in root.iterfind(M + "r/" + M + "t"))
    )


def _styles(package):
    """Оставляет форматы дат и безопасный набор признаков показа."""
    part = package.one(package.book, "styles")
    if not part:
        return {}, {}
    root = package.xml(part)
    formats = {
        **BUILTIN_FORMATS,
        **{int(e.get("numFmtId")): e.get("formatCode", "") for e in root.iter(M + "numFmt")},
    }
    fonts = root.findall(M + "fonts/" + M + "font")
    fills = root.findall(M + "fills/" + M + "fill")
    styles, dates = {}, {}
    for i, xf in enumerate(root.iterfind(M + "cellXfs/" + M + "xf")):
        fmt = formats.get(int(xf.get("numFmtId", "0")), "")
        if is_date_format(fmt) and not is_timedelta_format(fmt):
            dates[i] = fmt
        style = {}
        if fonts:
            font = fonts[int(xf.get("fontId", "0"))]
            if font.find(M + "b") is not None:
                style["bold"] = True
            if (size := font.find(M + "sz")) is not None:
                style["size"] = min(48, max(6, float(size.get("val"))))
        if fills:
            fill = fills[int(xf.get("fillId", "0"))].find(".//" + M + "fgColor")
            if fill is not None and fill.get("rgb"):
                style["fill"] = fill.get("rgb")[-6:]
        align = xf.find(M + "alignment")
        if align is not None:
            style["align"] = align.get("horizontal", "")
            style["wrap"] = align.get("wrapText") in ("true", "1")
        if style:
            styles[i] = style
    return styles, dates


def _date(value, fmt, mac):
    """Переводит серийное число без округления до секунд, сохраняя особый день Excel."""
    days = int(value.to_integral_value(rounding=ROUND_FLOOR))
    seconds = (value - days) * 86400
    # У серийного числа непосредственно перед полуночью округление может сменить сутки.
    if round(seconds * 1000) == 86400000:
        days += 1
        seconds = Decimal(0)
    clock = f"{int(seconds // 3600):02}:{int(seconds // 60 % 60):02}:{int(seconds % 60):02}"
    if seconds % 1:
        clock += format(seconds % 1, "f")[1:].rstrip("0")
    if 0 <= value < 1 and not any(letter in fmt.lower() for letter in "dy"):
        return "time", clock
    day = (
        "1900-02-29"
        if not mac and days == 60
        else (
            (date(1904, 1, 1) if mac else date(1899, 12, 31))
            + timedelta(days=days - int(not mac and days > 60))
        ).isoformat()
    )
    return ("datetime", day + "T" + clock) if seconds else ("date", day)


def _iso_date(raw):
    """Разбирает тип d, приводя явный часовой пояс к UTC без локального времени сервера."""
    if ":" not in raw:
        return "date", date.fromisoformat(raw).isoformat()
    if "T" in raw[1:] or " " in raw:
        stamp = datetime.fromisoformat(raw)
        if stamp.tzinfo:
            stamp = stamp.astimezone(UTC).replace(tzinfo=None)
        return "datetime", stamp.isoformat()
    clock = time.fromisoformat(raw)
    if clock.tzinfo:
        clock = datetime.combine(date(1970, 1, 1), clock).astimezone(UTC).time()
    return "time", clock.isoformat()


def _value(node, strings, fmt, mac):
    """Читает литерал либо результат формулы, не вычисляя её."""
    kind = node.get("t", "n")
    if kind == "inlineStr":
        return "text", _text(node.find(M + "is")) if node.find(M + "is") is not None else ""
    raw = node.findtext(M + "v")
    if raw is None or raw == "" and kind != "str":
        return None, None
    if kind == "s":
        require(0 <= int(raw) < len(strings))
        return "text", strings[int(raw)]
    if kind == "str":
        return "text", unescape(raw)
    if kind == "b":
        require(raw in ("1", "0", "true", "false"))
        return "boolean", "TRUE" if raw in ("1", "true") else "FALSE"
    if kind == "e":
        return "error", raw
    if kind == "d":
        return _iso_date(raw)
    require(kind == "n" and len(raw) <= 128 and Decimal(raw).is_finite())
    return _date(Decimal(raw), fmt, mac) if fmt else ("number", raw)


def _pictures(package, sheet):
    """Читает только встроенные растровые изображения и их фактические якоря."""
    part = package.one(sheet.part, "drawing")
    if not part:
        return
    links = package.links(part)
    for anchor in package.xml(part):
        image = anchor.find(".//{*}blip")
        if image is None or image.get(R + "embed") not in links:
            continue
        kind, name = links[image.get(R + "embed")]
        if kind != "image":
            continue
        package.spend("images")
        package.spend("bytes", package.z.getinfo(name).file_size)
        data = package.read(name)
        try:
            with Image.open(io.BytesIO(data), formats=["PNG", "JPEG", "GIF", "BMP"]) as img:
                package.spend("pixels", img.width * img.height)
                pic = dict(
                    src="data:"
                    + Image.MIME[img.format]
                    + ";base64,"
                    + base64.b64encode(data).decode(),
                    width=img.width,
                    height=img.height,
                )
        except UnidentifiedImageError:
            continue
        for tag in ("from", "to"):
            point = anchor.find("{*}" + tag)
            if point is not None:
                pic[tag] = [int(point.findtext("{*}" + key, "0")) + 1 for key in ("row", "col")] + [
                    int(point.findtext("{*}" + key, "0")) / 9525 for key in ("rowOff", "colOff")
                ]
        if "from" in pic:
            sheet.pictures.append(pic)


def _read_sheet(package, sheet, strings, dates):
    """Обходит только записанные ячейки, исключая покрытые позиции объединений."""
    root = package.xml(sheet.part)
    require(root.tag == M + "worksheet" and root.find(M + "sheetData") is not None)
    for element in root.iterfind(M + "mergeCells/" + M + "mergeCell"):
        package.spend("merges")
        c, r, d, s = range_boundaries(element.attrib["ref"])
        require(1 <= r <= s <= 1048576 and 1 <= c <= d <= 16384)
        sheet.merges.append((r, c, s, d))
    sheet.merges.sort()
    for col in root.iterfind(M + "cols/" + M + "col"):
        lo, hi = int(col.get("min")), int(col.get("max"))
        require(1 <= lo <= hi <= 16384 and (not sheet.columns or sheet.columns[-1]["end"] < lo))
        sheet.columns.append(
            dict(
                start=lo,
                end=hi,
                width=min(255, max(0, float(col.get("width", "9")))),
                hidden=col.get("hidden") in ("1", "true"),
            )
        )
    shared = {
        f.get("si"): Translator("=" + f.text, origin=f.getparent().get("r"))
        for f in root.iter(M + "f")
        if f.get("t") == "shared" and f.text
    }
    previous = pos = 0
    active = []
    spans = []
    # Порядок строк в OOXML возрастающий. Работаем по интервалам без развёртки высоты.
    for index, row in enumerate(root.iterfind(M + "sheetData/" + M + "row")):
        if index % 512 == 0:
            package.checkpoint("Чтение Excel")
        r = int(row.get("r", previous + 1))
        require(previous < r <= 1048576)
        previous = r
        if row.get("ht") or row.get("hidden"):
            package.spend("rows")
            sheet.rows[r] = dict(
                height=min(409, max(0, float(row.get("ht", "15")))),
                hidden=row.get("hidden") in ("1", "true"),
            )
        while active and active[0][0] < r:
            _, span = heappop(active)
            spans.remove(span)
        while pos < len(sheet.merges) and sheet.merges[pos][0] <= r:
            top, left, end, right = sheet.merges[pos]
            pos += 1
            if end < r:
                continue
            idx = bisect_left(spans, (left,))
            require(
                (not idx or spans[idx - 1][1] < left)
                and (idx == len(spans) or spans[idx][0] > right)
            )
            span = (left, right, top)
            heappush(active, (end, span))
            insort(spans, span)
        last = 0
        for node in row.iterfind(M + "c"):
            package.spend("entries")
            if package.remaining["entries"] % 4096 == 0:
                package.checkpoint("Чтение Excel")
            address = node.get("r", column_name(last + 1) + str(r))
            actual, col = coordinate_to_tuple(address)
            require(actual == r and last < col <= 16384)
            last = col
            idx = bisect_right(spans, (col + 1,))
            span = spans[idx - 1] if idx else None
            if span and span[1] >= col and (span[0] != col or span[2] != r):
                continue
            style = int(node.get("s", 0))
            kind, value = _value(node, strings, dates.get(style), package.mac)
            f = node.find(M + "f")
            if f is None and (kind is None or value == ""):
                continue
            package.spend("cells")
            package.spend("chars", len(value or ""))
            if f is None:
                cell = Cell(r, col, kind, value, style)
            else:
                if f.get("t") == "shared":
                    formula = shared[f.attrib["si"]].translate_formula(address)
                else:
                    require(f.text is not None)
                    formula = "=" + f.text
                package.spend("chars", len(formula))
                cell = Cell(
                    r,
                    col,
                    "formula",
                    formula,
                    style,
                    kind,
                    value,
                    value if value is not None else formula,
                )
            sheet.cells[cell.address] = cell
    _pictures(package, sheet)


def read_book(path, settings, checkpoint):
    """Читает все листы независимо от видимости и настроек печати."""
    try:
        with ZipFile(path) as z:
            package = Package(z, settings, checkpoint)
            part = package.one(package.book, "sharedStrings")
            strings = [_text(node) for node in package.xml(part).iter(M + "si")] if part else []
            styles, dates = _styles(package)
            for sheet in package.sheets:
                checkpoint("Чтение Excel")
                sheet.styles = styles
                _read_sheet(package, sheet, strings, dates)
            return package.sheets
    except INVALID as exc:
        raise DocumentError("Ошибка чтения данных XLSX") from exc
