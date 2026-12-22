# app/infrastructure/excel_report.py
"""PDF Excel из той же последовательности фактов, что используется для индекса."""

from collections import defaultdict
from datetime import datetime
from itertools import zip_longest

from reportlab.lib.pagesizes import A4
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen.canvas import Canvas

from app.infrastructure.reports import _fonts

INK, MUTED, BLUE, RED, GREEN = "#25313F", "#607080", "#28699E", "#B02551", "#167451"
WIDTH, HEIGHT = A4
EDGE = 35
RIGHT = WIDTH - EDGE
KINDS = {
    "changed": "Изменённые значения",
    "added": "Добавленные значения",
    "removed": "Удалённые значения",
}


def groups(changes, kind):
    """Собирает односторонние факты по точному значению, сохраняя адрес каждого участника."""
    buckets = defaultdict(list)
    for event in changes:
        if event.kind != kind:
            continue
        if kind == "changed":
            yield [event]
        else:
            c = event.old or event.new
            buckets[c.col, c.type, c.value, c.cache_type, c.cache].append(event)
    yield from buckets.values()


def addresses(batch):
    """Сжимает строго последовательные строки одного столбца без заполнения дыр."""
    cells = sorted((d.old or d.new for d in batch), key=lambda c: c.row)
    parts = []
    first = last = cells[0]
    for cell in [*cells[1:], None]:
        if not cell or cell.row != last.row + 1:
            parts.append(first.address if first == last else f"{first.address}:{last.address}")
            first = cell
        last = cell
    return ", ".join(parts)


def value_text(cell):
    """Отображает литерал, формулу и её доступный кэш раздельно."""
    if cell is None:
        return "Значение отсутствует"
    if cell.type == "formula":
        return (
            cell.value
            + "\nСохранённый результат — "
            + (repr(cell.cache) if cell.cache is not None else "нет данных")
        )
    return cell.value


def lines(value, width, size=9, bold=False):
    """Переносит строки с сохранением пробелов и делит непрерывные номера по символам."""
    font = "Report-Bold" if bold else "Report"
    result = []
    for line in str(value).expandtabs(4).split("\n"):
        if not line:
            result.append("")
        start = 0
        while start < len(line):
            end = start
            space = start
            length = 0
            while end < len(line):
                length += stringWidth(line[end], font, size)
                if length > width:
                    break
                if line[end].isspace():
                    space = end + 1
                end += 1
            if end < len(line) and space > start:
                end = space
            end = max(start + 1, end)
            result.append(line[start:end])
            start = end
    return result


def examples(details):
    """Выбирает компактную группу примеров одного листа по ширине и полноте контекста."""
    for kind in KINDS:
        best = (0, 0)
        chosen = None
        for meta, changes in details:
            rows = []
            for d in changes:
                if d.kind != kind:
                    continue
                values = [
                    d.identifier,
                    d.label or d.reasons[0],
                    d.old.value if d.old else "—",
                    d.new.value if d.new else "—",
                ]
                if all(
                    len(x) <= 80 and len(lines(x, w, 10, True)) == 1
                    for x, w in zip(values, (49, 224, 55, 55), strict=True)
                ):
                    rows.append(values + [d.old and d.old.address, d.new and d.new.address])
            rows.sort(key=lambda row: not row[0])
            rows = rows[:4]
            score = (len(rows), sum(bool(row[0]) for row in rows))
            if rows and score > best:
                chosen = (meta, rows)
                best = score
        if chosen:
            return chosen
    return None


class ExcelPDF:
    """Рисует таблицу с повторяемой шапкой и построчной пагинацией очень высоких записей."""

    def __init__(self, path, docs, checkpoint):
        """Закрепляет шрифты и имена двух реальных файлов."""
        _fonts()
        self.pdf = Canvas(str(path), pagesize=A4, pageCompression=1)
        self.pdf.setTitle("Сравнение редакций Excel")
        self.names = [docs[side]["name"] for side in ("old", "new")]
        self.checkpoint = checkpoint
        self.date = datetime.now().strftime("%d.%m.%Y")
        self.y = 0

    def text(self, x, y, value, size=10, color=INK, bold=False, right=False):
        """Выводит буквальный текст без интерпретации разметки."""
        self.pdf.setFillColor(color)
        self.pdf.setFont("Report-Bold" if bold else "Report", size)
        draw = self.pdf.drawRightString if right else self.pdf.drawString
        draw(x, HEIGHT - y, str(value))

    def rect(self, x, y, width, height, color="#F1F4F6", radius=5):
        """Добавляет фон карточки или строку заголовков."""
        self.pdf.setFillColor(color)
        self.pdf.roundRect(x, HEIGHT - y - height, width, height, radius, fill=1, stroke=0)

    def rule(self, y, x=EDGE, end=RIGHT):
        """Отделяет строки тонкой линией."""
        self.pdf.setStrokeColor("#DCDFE3")
        self.pdf.setLineWidth(0.5)
        self.pdf.line(x, HEIGHT - y, end, HEIGHT - y)

    def page(self, title, caption=""):
        """Повторяет колонтитулы при каждом переносе."""
        self.checkpoint("Формирование PDF")
        if self.y:
            self.pdf.showPage()
        self.rect(EDGE, 28, 3, 17, RED, 0)
        self.text(46, 41, "Сверка документов", 12, INK, True)
        self.text(RIGHT, 41, "EXCEL    /    " + self.date, 9, MUTED, True, True)
        self.text(EDGE, 86, title, 18 if caption else 23, INK, True)
        self.text(RIGHT, 86, caption, 10, MUTED, True, True)
        self.rule(800)
        self.text(EDGE, 816, lines("    /    ".join(self.names), 435, 9)[0], 9, MUTED)
        self.text(RIGHT, 816, f"Стр. {self.pdf.getPageNumber()}", 9, MUTED, True, True)
        self.y = 102

    def summary(self, total, details):
        """Печатает сводку с настоящими числами, без повторного подсчёта примеров."""
        self.page("Сравнение редакций Excel")
        for i, name in enumerate(self.names):
            x = EDGE + i * 268
            self.text(x, 112, ("Было", "Стало")[i], 10, (RED, BLUE)[i], True)
            for n, line in enumerate(lines(name, 216, 10)):
                self.text(x + 40, 112 + 12 * n, line)
                self.y = max(self.y, 134 + 12 * n)
        for i, (key, label, color) in enumerate(
            zip(
                ("total", *KINDS),
                ("Всего отличий", "Изменено", "Добавлено", "Удалено"),
                (INK, BLUE, GREEN, RED),
                strict=True,
            )
        ):
            x = EDGE + 133 * i
            self.rect(x, self.y, 126, 60)
            self.text(x + 12, self.y + 27, f"{total[key]:,}".replace(",", " "), 18, color, True)
            self.text(x + 12, self.y + 46, label, 10, MUTED)
        self.y += 96
        sample = examples(details)
        if sample:
            meta, rows = sample
            self.text(EDGE, self.y, meta["name"], 15, INK, True)
            self.text(
                EDGE,
                self.y + 20,
                "Сравнение по адресам ячеек"
                if meta["mode"] == "coordinate"
                else "Примеры отличий в ячейках",
                10,
                MUTED,
            )
            self.y += 36
            self.rect(EDGE, self.y, RIGHT - EDGE, 28, "#ECF1F5", 0)
            for x, label in zip(
                (44, 102, 343, 457), ("Пункт", "Параметр", "Было", "Стало"), strict=True
            ):
                self.text(x, self.y + 18, label, 10, INK, True)
            self.y += 28
            for number, label, before, after, old, new in rows:
                self.text(44, self.y + 25, number or "—", 10, MUTED, True)
                self.text(102, self.y + 25, label)
                for x, value, addr, col in ((343, before, old, RED), (457, after, new, BLUE)):
                    self.text(x, self.y + 25, value, 10, col, True)
                    if addr:
                        self.text(x + 61, self.y + 25, addr, 8, MUTED)
                self.y += 41
                self.rule(self.y)
            self.y += 38
        elif total["total"] == 0:
            self.text(EDGE, self.y, "Различий в значениях ячеек не найдено.", 12)
            self.y += 36
        affected = [
            m
            for m, _ in details
            if m["counts"]["total"] or m["action"] or m["mode"] == "coordinate"
        ]
        self.text(EDGE, self.y, "Сводка по листам", 15, INK, True)
        self.text(
            RIGHT,
            self.y,
            f"С отличиями {total['affected']} из {total['sheets']}",
            10,
            BLUE,
            True,
            True,
        )
        self.y += 26
        midpoint = (len(affected) + 1) // 2
        for pair in zip_longest(affected[:midpoint], affected[midpoint:]):
            labels = []
            for m in pair:
                if m is None:
                    labels.append([])
                    continue
                name = (
                    m["name"]
                    + {"added": " · лист добавлен", "removed": " · лист удалён", "": ""}[
                        m["action"]
                    ]
                )
                if m["mode"] == "coordinate":
                    name += "\nСравнение по адресам ячеек"
                labels.append(lines(name, 202, 9))
            height = 7 + 11 * max(map(len, labels))
            if self.y + height > 785:
                self.page("Сводка по листам", "Продолжение")
            for x, meta, parts in zip((EDGE, 303), pair, labels, strict=True):
                if meta:
                    for n, line in enumerate(parts):
                        self.text(x, self.y + 11 * n, line, 9)
                    self.text(x + 246, self.y, meta["counts"]["total"], 9, INK, True, True)
                    self.rule(self.y + height - 13, x, x + 246)
            self.y += height
        if self.y > 715:
            self.page("Сводка по листам", "Продолжение")
        self.rect(EDGE, self.y, RIGHT - EDGE, 61)
        for n, note in enumerate(
            (
                "Сравнены значения ячеек внутри одноимённых листов с учётом смещений строк и столбцов.",
                "Одинаковые добавления объединены в диапазоны. Счётчики учитывают каждую ячейку.",
                "Оформление и изображения не сравнивались. Полный перечень отличий приведён далее.",
            )
        ):
            self.text(47, self.y + 18 + 15 * n, note, 8.5)

    def heading(self, kind, count):
        """Повторяет тип изменения и названия колонок."""
        self.page(KINDS[kind], f"Всего  {count}")
        self.rect(EDGE, 96, RIGHT - EDGE, 24, "#ECF1F5", 0)
        for x, title, color in (
            (43, "Лист и адрес", INK),
            (176, "Было", RED),
            (374, "Стало", BLUE),
        ):
            self.text(x, 112, title, 10, color, True)
        self.y = 120

    def row(self, meta, batch, count):
        """Выводит полный факт или строго обратимую группу в пределах листа."""
        d = batch[0]
        address = (
            f"{d.old.address}  /  {d.new.address}" if d.kind == "changed" else addresses(batch)
        )
        if len(batch) > 1:
            address += f"  × {len(batch)}"
        notes = [meta["name"], address]
        if d.label:
            notes.append(d.label)
        if meta["mode"] == "coordinate":
            notes.append("Сравнение по адресам ячеек")
        if d.kind == "changed":
            notes.extend(d.reasons)
            if d.old.type != d.new.type:
                notes.append(d.old.type + " → " + d.new.type)
        fields = (
            lines("\n".join(notes), 122, 9, True),
            lines(value_text(d.old), 186),
            lines(value_text(d.new), 176),
        )
        length = max(map(len, fields))
        pos = 0
        while pos < length:
            available = int((790 - self.y - 15) // 12)
            if available < 2 or pos == 0 and available < length <= 53:
                self.heading(d.kind, count)
                available = 54
            take = min(available, length - pos)
            for i, parts in enumerate(fields):
                for n, line in enumerate(parts[pos : pos + take]):
                    self.text(
                        (43, 176, 374)[i],
                        self.y + 17 + n * 12,
                        line,
                        9,
                        MUTED if not i and pos + n else INK,
                        not i and not pos + n,
                    )
            self.y += 15 + take * 12
            self.rule(self.y)
            pos += take


def render_excel(path, docs, total, details, checkpoint):
    """Создаёт PDF независимо от выбранных в интерфейсе листа и фильтра."""
    report = ExcelPDF(path, docs, checkpoint)
    report.summary(total, details)
    for kind in KINDS:
        if total[kind]:
            report.heading(kind, total[kind])
            for meta, changes in details:
                for batch in groups(changes, kind):
                    report.row(meta, batch, total[kind])
    report.pdf.save()
