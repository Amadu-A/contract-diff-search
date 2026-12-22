# tests/integration/test_excel.py
"""Сравнение с независимым журналом операций и полная проверка частных книг."""

import hashlib
import io
import json
import random
import secrets
from collections import Counter
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter
from pypdf import PdfReader

from app.bootstrap import build_service
from app.settings import ROOT
from app.web.api import create_app

SAMPLES = ROOT / "examples/excel"
OUT = ROOT / ".cache/excel"
ROUTE = "/api/v1/comparisons"


def generate(seed, folder):
    """Записывает две независимые таблицы и журнал по внутренним идентификаторам."""
    randomizer = random.Random(seed)
    count = randomizer.randrange(13, 49)
    ids = randomizer.sample(range(1000000), count + 5)
    keys = [f"SKU-{number}" for number in ids]
    old = keys[:count]
    new = [keys[-1], *old[1:4], keys[-2], *old[4:8], *old[9:-1], keys[-3]]
    labels = randomizer.sample(
        ["Остаток", "Артикул", "Маршрут", "База", "Тариф", "Склад"], randomizer.randrange(3, 7)
    )
    records = {
        key: {col: f"{col}-{randomizer.randrange(100000000)}" for col in labels} for key in keys
    }
    del records[old[4]][labels[-1]]
    # Ключи журнала не зависят от того, как сервис выровняет ячейки.
    coordinates = []
    paths = []
    for side, order in enumerate((old, new)):
        book = Workbook()
        sheet = book.active
        sheet.title = f"Товары {seed}"
        columns = ["Ключ", *labels]
        if side:
            columns.insert(randomizer.randrange(1, len(columns)), "Наличие")
        offset = randomizer.randrange(1, 8)
        sheet.append([])
        log = {}
        for r, key in enumerate(["", *order], offset):
            for c, col in enumerate(columns, 1):
                value = (
                    col
                    if not key
                    else key
                    if col == "Ключ"
                    else "Есть"
                    if col == "Наличие"
                    else records[key].get(col)
                )
                if side and key == old[3] and col == labels[0]:
                    value = "Новое значение"
                if value is not None:
                    sheet.cell(r, c, value)
                    log[key, col] = (f"{get_column_letter(c)}{r}", value)
        coordinates.append(log)
        path = folder / f"{uuid4()}.xlsx"
        book.save(path)
        paths.append(path)
    a, b = coordinates
    expected = Counter(
        (a.get(k), b.get(k))
        for k in a.keys() | b.keys()
        if k not in a or k not in b or a[k][1] != b[k][1]
    )
    return paths, expected


def read_pair(files, settings):
    """Использует промышленный адаптер без передачи эталона."""
    from app.infrastructure.xlsx import read_book

    return [read_book(path, settings, lambda stage: None) for path in files]


@pytest.mark.parametrize("seed", range(30))
def test_independent_edits(seed, settings, tmp_path):
    """Сверяет адрес и значение каждой стороны после вставок и удалений."""
    from app.domain.spreadsheet import compare_sheets

    files, expected = generate(seed, tmp_path)
    old, new = read_pair(files, settings)
    result = compare_sheets(old[0], new[0])
    assert result.mode == "aligned"
    assert (
        Counter(
            (d.old and (d.old.address, d.old.value), d.new and (d.new.address, d.new.value))
            for d in result.differences
        )
        == expected
    )


def project(sheets):
    """Копирует ровно три поля ячейки, без сопоставления и исправления результата."""
    return {
        "sheets": [
            {
                "name": name,
                "differences": [
                    {
                        "kind": d["kind"],
                        **{
                            side: {key: d[side][key] for key in ("address", "type", "value")}
                            if d[side]
                            else None
                            for side in ("old", "new")
                        },
                    }
                    for d in events
                ],
            }
            for name, events in sheets
        ]
    }


def collect(client, url):
    """Обходит все страницы настоящего HTTP-ответа до последней записи."""
    result = client.get(url + "/result").json()
    sheets = {s["id"]: (s["name"], []) for s in result["sheets"]}
    offset = 0
    while True:
        batch = client.get(url + "/differences", params={"offset": offset, "limit": 127}).json()
        for item in batch["items"]:
            sheets[item["sheet_id"]][1].append(item)
        offset += len(batch["items"])
        if offset == batch["total"]:
            break
        assert batch["items"]
    return project(sheets.values())


@pytest.fixture
def excel(settings):
    """Сохраняет реальный конвейер и заменяет только публикацию в сеть."""
    service = build_service(settings)
    sent = []
    service.publisher.publish = lambda job_id, **kwargs: sent.append((job_id, kwargs))
    with TestClient(create_app(settings, service)) as client:
        client.get("/")
        client.headers["X-Requested-With"] = "ContractDiff"
        yield client, service, sent


def submit(client, files):
    """Загружает книги со случайными именами и заведомо включёнными настройками ИИ."""
    return client.post(
        ROUTE,
        files={
            k: (f"{uuid4()}.xlsx", p.read_bytes())
            for k, p in zip(("old", "new"), files, strict=True)
        },
        data={"use_ai": "true", "ai_full": "true", "ai_unverified": "true"},
    )


def test_contract(excel, tmp_path):
    """Проверяет вход, смешанную пару, окно, навигацию, форматы и запрет ИИ."""
    client, service, sent = excel
    files, expected = generate(100, tmp_path)
    mixed = client.post(
        ROUTE, files={"old": ("a.xlsx", files[0].read_bytes()), "new": ("b.pdf", b"x")}
    )
    assert mixed.status_code == 422 and "два файла XLSX" in mixed.text and not sent
    response = submit(client, files)
    assert response.status_code == 202, response.text
    job = response.json()
    assert job["comparison_type"] == "spreadsheet"
    assert not any(job[key] for key in ("use_ai", "ai_full", "ai_unverified", "ai_progress"))
    assert sent == [(job["id"], {"spreadsheet": True})]
    url = ROUTE + "/" + job["id"]
    service.process(job["id"])
    service.process(job["id"])
    assert client.get(url).json()["status"] == "completed"
    result = client.get(url + "/result").json()
    assert result["statistics"]["total"] == len(expected)
    assert "cells" not in result["sheets"][0]
    sheet = result["sheets"][0]["id"]
    preview = client.get(url + "/preview/new", params={"sheet_id": sheet}).json()
    assert preview["cells"]
    for query in ("row_start=0", "col_count=99999", "row_start=1048577", "sheet_id=unknown"):
        assert client.get(url + "/preview/new?" + query).status_code in (404, 422)
    item = client.get(url + "/differences?kind=changed").json()["items"][0]
    assert client.get(url + "/differences/" + item["id"]).json() == item
    assert client.get(url + "/search/new", params={"sheet_id": sheet, "q": "Новое"}).json()["items"]
    assert client.post(url + "/ai/retry").status_code == 422 and len(sent) == 1
    assert client.get(url + "/export/old?format=xlsx").status_code in (409, 422)
    assert client.get(url + "/report").content.startswith(b"%PDF")
    assert client.get(url + "/export/new?format=xlsx").content.startswith(b"PK")
    assert client.delete(url).status_code == 204
    assert client.get(url + "/report").status_code == 410


def test_fresh_seed(tmp_path, settings):
    """Публикует случайный seed для воспроизведения независимого прогона."""
    seed = secrets.randbits(32)
    print("Excel seed", seed)
    test_independent_edits(seed, settings, tmp_path)


@pytest.mark.real
def test_matrix(excel, settings):
    """Сначала сохраняет фактические ответы, затем открывает независимую матрицу."""
    from app.domain.spreadsheet import AlignmentError, compare_sheets

    files = [SAMPLES / "prev.xlsx", SAMPLES / "after.xlsx"]
    client, service, _ = excel
    old, new = read_pair(files, settings)
    results = [compare_sheets(a, b) for a, b in zip(old, new, strict=True)]
    actual = project(
        (a.name, [d.public() for d in r.differences]) for a, r in zip(old, results, strict=True)
    )
    OUT.mkdir(exist_ok=True, parents=True)
    (OUT / "domain.json").write_text(json.dumps(actual, ensure_ascii=False), encoding="utf-8")
    response = submit(client, files)
    assert response.status_code == 202, response.text
    job_id = response.json()["id"]
    service.process(job_id)
    url = ROUTE + "/" + job_id
    assert client.get(url).json()["status"] == "completed", client.get(url).json()
    http = collect(client, url)
    (ROOT / ".cache/excel-actual.json").write_text(
        json.dumps(http, ensure_ascii=False), encoding="utf-8"
    )
    assert actual == http
    for end, filename in (("/report", "report.pdf"), ("/export/new?format=xlsx", "annotated.xlsx")):
        download = client.get(url + end)
        assert download.status_code == 200, download.text[:100]
        (OUT / filename).write_bytes(download.content)
    assert PdfReader(OUT / "report.pdf").pages
    exported = load_workbook(OUT / "annotated.xlsx")
    from zipfile import ZipFile

    from openpyxl.utils.cell import range_boundaries

    from app.infrastructure.excel_report import addresses, groups

    original = load_workbook(files[1])
    assert exported.sheetnames[:-1] == original.sheetnames
    with ZipFile(files[1]) as source, ZipFile(OUT / "annotated.xlsx") as copy:
        assert copy.testzip() is None
        for key in source.namelist():
            if key.startswith(
                ("xl/drawings/", "xl/media/", "xl/charts/", "xl/styles.xml", "xl/sharedStrings")
            ):
                assert source.read(key) == copy.read(key)
    matrix = json.loads((SAMPLES / "expected_matrix.json").read_text("utf-8"))
    coordinates = []
    removed = []
    batches = Counter()
    for data, comparison in zip(new, results, strict=True):
        for cell in data.cells.values():
            assert (
                exported[data.name][cell.address].value == original[data.name][cell.address].value
            )
        for d in comparison.differences:
            if d.new:
                note = exported[data.name][d.new.address].comment.text
                assert d.new.address in note and d.new.value in note
                if d.old:
                    assert d.old.address in note and d.old.value in note
            else:
                removed.append((data.name, d.old.address, d.old.value))
        for kind in ("added", "removed"):
            for batch in groups(comparison.differences, kind):
                if kind == "added":
                    assert len({(d.new.col, d.new.key) for d in batch}) == 1
                    batches[batch[0].new.key] += len(batch)
                expanded = []
                for interval in addresses(batch).split(", "):
                    low, start, high, end = range_boundaries(interval)
                    assert low == high
                    expanded.extend(get_column_letter(low) + str(i) for i in range(start, end + 1))
                assert expanded == [(d.old or d.new).address for d in batch]
    assert sorted(batches.values())[-2:] == [700, 700]
    assert list(exported.worksheets[-1].values)[1:] == removed

    def force(*args):
        raise AlignmentError("forced")

    for a, b, r, ref in zip(old, new, results, matrix["sheets"], strict=True):
        assert a.name == b.name == ref["name"]
        assert r.mode == "aligned"
        assert set(r.equal_pairs) == set(map(tuple, ref["equal_pairs"]))
        assert len(r.equal_pairs) == len(ref["equal_pairs"])
        assert all(a.cells[left].key == b.cells[right].key for left, right in r.equal_pairs)
        assert len(a.cells) == ref["old_nonempty"] and len(b.cells) == ref["new_nonempty"]
        fallback = compare_sheets(a, b, align=force)
        coordinates.append((a.name, [d.public() for d in fallback.differences]))
        assert fallback.mode == "coordinate"
        expected_keys = {
            k
            for k in a.cells.keys() | b.cells.keys()
            if k not in a.cells or k not in b.cells or a.cells[k].key != b.cells[k].key
        }
        assert len(expected_keys) == len(fallback.differences)
        assert expected_keys == {(d.old or d.new).address for d in fallback.differences}
        assert all(
            not d.old or not d.new or d.old.address == d.new.address for d in fallback.differences
        )
        assert Counter(d.kind for d in fallback.differences) == Counter(ref["coordinate_baseline"])
        assert not compare_sheets(a, a).differences and not compare_sheets(b, b).differences
        reverse = compare_sheets(b, a)
        assert set(reverse.equal_pairs) == {(y, x) for x, y in r.equal_pairs}
        assert {
            (d.new and d.new.address, d.old and d.old.address) for d in reverse.differences
        } == {(d.old and d.old.address, d.new and d.new.address) for d in r.differences}
        assert all(exported[a.name][d.new.address].comment for d in r.differences if d.new)
    for path, info in zip(files, matrix["inputs"].values(), strict=True):
        assert hashlib.sha256(path.read_bytes()).hexdigest() == info["sha256"]
    from scripts.check_excel_matrix import evaluate

    evaluate(matrix, actual)
    (OUT / "coordinate.json").write_text(
        json.dumps(project(coordinates), ensure_ascii=False), encoding="utf-8"
    )
    (OUT / "equal-pairs.json").write_text(
        json.dumps(
            {a.name: r.equal_pairs for a, r in zip(old, results, strict=True)}, ensure_ascii=False
        ),
        encoding="utf-8",
    )


def rewrite(path, patch):
    """Изменяет временную тестовую копию архива, не затрагивая контрольные данные."""
    from zipfile import ZIP_DEFLATED, ZipFile

    with ZipFile(path) as archive:
        parts = {key: archive.read(key) for key in archive.namelist()}
    patch(parts)
    with ZipFile(path, "w", ZIP_DEFLATED) as archive:
        for key, data in parts.items():
            archive.writestr(key, data)


def test_xlsx_types_notes_and_hidden(excel, settings, tmp_path):
    """Проверяет эпохи, скрытие, типы, разделение кэшей и сохранность OOXML."""
    from datetime import date, time
    from zipfile import ZipFile

    from lxml import etree
    from openpyxl.chart import BarChart, Reference
    from openpyxl.comments import Comment
    from openpyxl.utils.datetime import CALENDAR_MAC_1904
    from openpyxl.worksheet.datavalidation import DataValidation

    paths = []
    for i in range(2):
        book = Workbook()
        if i:
            book.epoch = CALENDAR_MAC_1904
        tab = book.active
        tab.title = "Бланк "
        tab.append(
            [
                date(2020, 2, 1),
                time(12, 30),
                True,
                " ",
                0,
                "0",
                "#N/A",
                "=E1",
                "=E1",
                "=E1",
                "=E1" if not i else "=1",
            ]
        )
        tab.merge_cells("C2:G5")
        tab["C2"] = "Вариант " + str(i)
        tab["C2"].comment = Comment("Исходное", "А")
        tab["C2"].font = Font(bold=bool(i))
        dv = DataValidation(type="list", formula1='"one,two"')
        tab.add_data_validation(dv)
        dv.add("E1")
        chart = BarChart()
        chart.add_data(Reference(tab, min_col=5, min_row=1, max_row=1))
        tab.add_chart(chart, "B8")
        tab.row_dimensions[2].hidden = True
        tab.column_dimensions["C"].hidden = True
        tab["XFD1048576"] = "Край" + str(i)
        book.create_sheet("Удалённые значения")
        book.create_sheet("Новое" if i else "Старое")
        hidden = book.create_sheet("Скрытый")
        hidden.sheet_state = "veryHidden"
        hidden["A1"] = "Данные " + str(i)
        if not i:
            hidden["E7"] = "=Текст"
            hidden["E7"].data_type = "s"
        path = tmp_path / f"{i}.xlsx"
        book.save(path)

        def caches(parts, side=i):
            key = "xl/worksheets/sheet1.xml"
            xml = etree.fromstring(parts[key])
            for ref, v in zip("HIJK", ("0", str(side), None if side else "0", "0"), strict=True):
                cell = xml.find(f".//{{*}}c[@r='{ref}1']")
                cell.find("{*}v").text = v
            for ref in "HI":
                formula = xml.find(f".//{{*}}c[@r='{ref}1']/{{*}}f")
                formula.set("t", "shared")
                formula.set("si", "0")
                if ref == "I":
                    formula.text = None
            parts[key] = etree.tostring(xml)

        rewrite(path, caches)
        paths.append(path)
    old, new = read_pair(paths, settings)
    assert old[0].cells["A1"].key == new[0].cells["A1"].key == ("date", "2020-02-01")
    assert old[0].cells["B1"].key == new[0].cells["B1"].key == ("time", "12:30:00.00000000000576")
    assert [old[0].cells[c + "1"].type for c in "CDEFG"] == [
        "boolean",
        "text",
        "number",
        "text",
        "error",
    ]
    assert old[0].cells["I1"].value == "=F1"
    client, service, _ = excel
    job = submit(client, paths).json()["id"]
    service.process(job)
    url = ROUTE + "/" + job
    result = client.get(url + "/result").json()
    assert [m["action"] for m in result["sheets"]] == ["", "", "removed", "", "added"]
    assert result["statistics"]["total"] == 6
    items = client.get(url + "/differences?sheet_id=s1").json()["items"]
    assert {d["old"]["address"] for d in items} == {"I1", "K1", "C2", "XFD1048576"}
    a = client.get(url + "/preview/new?row_start=4&col_start=5").json()
    assert any(c["address"] == "C2" for c in a["cells"])
    assert (
        client.get(
            url + "/preview/new?row_start=1048576&row_count=1&col_start=16384&col_count=1"
        ).json()["cells"][0]["address"]
        == "XFD1048576"
    )
    out = tmp_path / "export.xlsx"
    out.write_bytes(client.get(url + "/export/new?format=xlsx").content)
    final = load_workbook(out)
    assert final.worksheets[-1].title == "Удалённые значения (2)"
    assert (
        final.worksheets[-1]["C2"].value == "=Текст" and final.worksheets[-1]["C2"].data_type == "s"
    )
    assert final["Скрытый"].sheet_state == "veryHidden"
    tab = final.active
    assert tab.column_dimensions["C"].hidden and tab.row_dimensions[2].hidden
    assert tab["C2"].comment.text.startswith("Исходное") and "Вариант 0" in tab["C2"].comment.text
    assert len(tab.data_validations.dataValidation) == len(tab._charts) == 1
    assert load_workbook(out, data_only=True).active["I1"].value == 1
    with ZipFile(paths[1]) as source, ZipFile(out) as copy:
        assert copy.testzip() is None
        for key in source.namelist():
            if key.endswith(".vml"):
                shape_ids = {e.get("id") for e in etree.fromstring(source.read(key)) if e.get("id")}
                assert shape_ids <= {e.get("id") for e in etree.fromstring(copy.read(key))}
            elif key.startswith(("xl/drawings/", "xl/charts/", "xl/styles.xml")):
                assert source.read(key) == copy.read(key)


@pytest.mark.parametrize("attack", ["macro", "entity", "unsafe", "oversize", "not-book", "bad-rel"])
def test_invalid_packages(excel, tmp_path, attack):
    """Проверяет отказ до очереди и отсутствие файлов отклонённого задания."""
    paths, _ = generate(11, tmp_path)

    def attack_zip(parts):
        if attack == "bad-rel":
            parts["_rels/.rels"] = parts["_rels/.rels"].replace(b"xl/workbook.xml", b"../outside")
        elif attack == "not-book":
            del parts["[Content_Types].xml"]
        elif attack == "oversize":
            parts["xl/extra.xml"] = b"0" * 2000000
        elif attack == "entity":
            parts["xl/extra.xml"] = "<!DOCTYPE root><root/>".encode("utf-16")
        else:
            parts["xl/vbaProject.bin" if attack == "macro" else "xl/../../a"] = b"test"

    rewrite(paths[0], attack_zip)
    client, service, sent = excel
    response = submit(client, paths)
    assert response.status_code == 422 and not sent
    assert not list(service.storage.root.iterdir())


def test_integration_access_and_expiry(excel, settings, tmp_path):
    """Применяет настройки интеграции до отпечатка и защищает индекс и обе выгрузки."""
    from urllib.parse import parse_qs, urlsplit

    from pydantic import SecretStr

    from app.web.api import INTEGRATION

    client, service, sent = excel
    settings.public_base_url = "https://example.test"
    settings.telegram_integration_token = SecretStr("j" * 40)
    files, _ = generate(49, tmp_path)
    headers = {"Authorization": "Bearer " + "j" * 40, "Idempotency-Key": "book-token-1"}

    def send(flag):
        return client.post(
            INTEGRATION,
            headers=headers,
            files={k: (p.name, p.read_bytes()) for k, p in zip(("old", "new"), files, strict=True)},
            data={"ai_full": flag, "ai_unverified": flag},
        )

    response = send("true")
    assert response.status_code == 202, response.text
    job = response.json()["job_id"]
    assert send("false").json()["job_id"] == job and len(sent) == 1
    service.process(job)
    status = client.get(INTEGRATION + "/" + job, headers=headers).json()
    assert status["result_ready"] and status["statistics"]["total"] > 0 and not status["ai"]
    link = client.post(INTEGRATION + "/" + job + "/access-link", headers=headers).json()["url"]
    ticket = parse_qs(urlsplit(link).fragment)["ticket"][0]
    url = ROUTE + "/" + job
    paths = ["/preview/old", "/report", "/export/new?format=xlsx", "/differences"]
    for path in paths:
        assert client.get(url + path).status_code in (403, 404)
    assert client.post("/api/v1/result-access", json={"ticket": ticket}).status_code == 200
    for path in paths:
        assert client.get(url + path).status_code == 200
    assert client.delete(url).status_code in (403, 404)
    service.repository.update(job, expires=1)
    assert client.get(url + "/result").status_code in (403, 404, 410)


def test_cancellation_and_read_error(excel, tmp_path, monkeypatch):
    """Отмена до экспорта и повреждение после приёма не создают частичный успех."""
    client, service, _ = excel
    files, _ = generate(2, tmp_path)
    job = submit(client, files).json()["id"]
    folder = service.storage.directory(job)
    (folder / "old.xlsx").write_bytes(b"bad")
    service.process(job)
    assert client.get(ROUTE + "/" + job).json()["status"] == "failed"
    job = submit(client, files).json()["id"]
    folder = service.storage.directory(job)
    run = service.spreadsheet.process

    def wrapped(current, path, checkpoint):
        def cancel(stage):
            if stage == "Сохранение PDF":
                assert client.post(ROUTE + "/" + current.id + "/cancel").status_code == 200
            checkpoint(stage)

        return run(current, path, cancel)

    monkeypatch.setattr(service.spreadsheet, "process", wrapped)
    service.process(job)
    assert client.get(ROUTE + "/" + job).json()["status"] == "cancelled"
    assert not folder.exists()


def test_notes_local_failure_and_long_report(excel, tmp_path):
    """Ошибка размера примечания не обрезает PDF и не скрывает факты."""
    client, service, _ = excel
    files = []
    for i in range(2):
        book = Workbook()
        text = ("Многострочный текст <&> " + str(i) + "\n") * 780
        unique = "КонечнаяМетка" + str(i)
        book.active["A1"] = text + unique
        path = tmp_path / f"long-{i}.xlsx"
        book.save(path)
        files.append(path)
    job = submit(client, files).json()["id"]
    service.process(job)
    url = ROUTE + "/" + job
    assert client.get(url + "/export/new?format=xlsx").status_code == 409
    report = PdfReader(io.BytesIO(client.get(url + "/report").content))
    assert len(report.pages) > 3
    content = "".join(p.extract_text() for p in report.pages)
    assert "КонечнаяМетка0" in content and "КонечнаяМетка1" in content
    assert "Многострочный текст <&>" in content


@pytest.mark.real
def test_transformed_journal(settings, tmp_path):
    """Сверяет преобразованные копии с перенесёнными адресами независимого журнала."""
    from openpyxl.utils.cell import coordinate_to_tuple

    from app.domain.spreadsheet import compare_sheets
    from app.infrastructure.excel_report import groups

    matrix = json.loads((SAMPLES / "expected_matrix.json").read_text("utf-8"))
    # Для теста выбираем по журналу реальную замену, совпадение и одно повторяющееся добавление.
    target = matrix["sheets"][1]
    revert = next(d for d in target["differences"] if d["old"] and d["old"]["address"] == "C189")
    target["differences"].remove(revert)
    assert ["C150", "C157"] in target["equal_pairs"]
    target["equal_pairs"].remove(["C150", "C157"])
    repeated = next(d for d in target["differences"] if d["new"] and d["new"]["address"] == "D157")
    change = "Новая запись " + uuid4().hex
    repeated["new"]["value"] = change
    paths = []
    for i, name in enumerate(("prev.xlsx", "after.xlsx")):
        book = load_workbook(SAMPLES / name)
        tab = book.worksheets[1]
        if i:
            tab["C190"].font = Font(italic=True)
            tab["C196"] = revert["old"]["value"]
            tab["C157"] = change
            tab["D157"] = change
            # Столбец с независимыми опорами переносится под другую букву.
            for cell in list(tab["F"]):
                if cell.value is not None:
                    tab.cell(cell.row, 27, cell.value)
                    cell.value = None
        else:
            target["differences"].append(
                dict(
                    kind="changed",
                    old=dict(address="C150", type="text", value=tab["C150"].value),
                    new=dict(address="C157", type="text", value=change),
                )
            )
        for j, sheet in enumerate(book):
            sheet.title = f"Раздел {j} α "
            if i:
                matrix["sheets"][j]["name"] = sheet.title
            # Сначала снимаем объединение в копии, чтобы openpyxl не сдвигал пустые прокси.
            for area in list(sheet.merged_cells.ranges):
                sheet.unmerge_cells(str(area))
            sheet.insert_rows(105 if i else 98, 6 if i else 3)
            sheet.insert_rows(1, 7 if i else 2)
        for j, record in enumerate(matrix["sheets"]):

            def address(ref, index=j, side=i):
                r, c = coordinate_to_tuple(ref)
                if side and index == 1 and c == 6:
                    c = 27
                if r >= (105 if side else 98):
                    r += 6 if side else 3
                return get_column_letter(c) + str(r + (7 if side else 2))

            for d in record["differences"]:
                cell = d[("old", "new")[i]]
                if cell:
                    cell["address"] = address(cell["address"])
            for pair in record["equal_pairs"]:
                pair[i] = address(pair[i])
        if i:
            book.move_sheet(book.worksheets[-1], offset=-len(book.worksheets) + 1)
        path = tmp_path / f"{uuid4()}.xlsx"
        book.save(path)
        paths.append(path)
    old, new = read_pair(paths, settings)
    right = {s.name: s for s in new}
    results = [compare_sheets(a, right[a.name]) for a in old]
    actual = project(
        (a.name, [d.public() for d in r.differences]) for a, r in zip(old, results, strict=True)
    )
    from scripts.check_excel_matrix import evaluate

    evaluate(matrix, actual)
    assert any(
        len(batch) == 1 and batch[0].new.value == change
        for batch in groups(results[1].differences, "added")
    )


def test_local_fallback_and_serialization(excel, tmp_path, monkeypatch):
    """Отказ одного выравнивания не перезаписывает второй одинаковый набор записей."""
    from app.domain.spreadsheet import AlignmentError, compare_sheets
    from app.infrastructure import workbook

    paths = []
    for i in range(2):
        book = Workbook()
        book.active.title = "Партия"
        book.create_sheet("Партия 2")
        for tab in book:
            tab.append(["Ключ", "Цена"])
            if i and tab == book.active:
                tab.append(["Иной", 3])
            tab.append(["К", 10])
            tab.append(["Л", 20])
        path = tmp_path / f"{i}.xlsx"
        book.save(path)
        paths.append(path)

    def fail(*args):
        raise AlignmentError("anchors")

    def compare(a, b, *args, **kwargs):
        if a.name == "Партия":
            kwargs["align"] = fail
        return compare_sheets(a, b, *args, **kwargs)

    monkeypatch.setattr(workbook, "compare_sheets", compare)
    client, service, _ = excel
    job = submit(client, paths).json()["id"]
    service.process(job)
    result = service.storage.restore_result(job)
    assert [s["mode"] for s in result.sheets] == ["coordinate", "aligned"]
    assert [s["counts"]["total"] for s in result.sheets] == [6, 0]
    assert "Сравнение по адресам ячеек" in "".join(
        p.extract_text()
        for p in PdfReader(io.BytesIO(client.get(ROUTE + "/" + job + "/report").content)).pages
    )


def test_failed_publisher_and_forbidden_adapters(excel, tmp_path, monkeypatch):
    """Проверяет изолированное выполнение без OCR и VLM и очистку при отказе брокера."""
    from app.domain.models import DocumentError

    client, service, _ = excel
    paths, _ = generate(60, tmp_path)

    def forbidden(*args, **kwargs):
        pytest.fail("Недопустимый вызов адаптера документов")

    for adapter, method in (
        (service.extractor, "extract"),
        (service.extractor, "is_signed"),
        (service.verifier, "verify"),
        (service.exporter, "export"),
    ):
        monkeypatch.setattr(adapter, method, forbidden)
    job = submit(client, paths).json()["id"]
    service.process(job)
    assert client.get(ROUTE + "/" + job).json()["status"] == "completed"
    client.delete(ROUTE + "/" + job)

    def failed(*args, **kwargs):
        raise DocumentError("Очередь недоступна", status_code=503)

    monkeypatch.setattr(service.publisher, "publish", failed)
    assert submit(client, paths).status_code == 503
    assert not list(service.storage.root.iterdir())


def test_empty_visibility_style_and_signed_copy(excel, tmp_path):
    """Пустые листы и стили не влияют на счётчик, подпись запрещает только аннотации."""
    client, service, _ = excel
    paths = []
    for i in range(2):
        book = Workbook()
        book.active["A1"] = "Без изменения"
        book.active["A1"].font = Font(italic=bool(i))
        if i:
            book.active.merge_cells("A1:C1")
            book.create_sheet("Добавлен")
        path = tmp_path / f"empty{i}.xlsx"
        book.save(path)
        paths.append(path)
    rewrite(paths[1], lambda parts: parts.update({"_xmlsignatures/sig1.xml": b"<signature/>"}))
    job = submit(client, paths).json()["id"]
    service.process(job)
    url = ROUTE + "/" + job
    summary = client.get(url + "/result").json()
    assert summary["statistics"]["total"] == 0
    assert summary["sheets"][1]["action"] == "added"
    assert client.get(url + "/export/new?format=xlsx").status_code == 409
    assert client.get(url + "/report").status_code == 200


def test_excel_queue_routing(settings, monkeypatch):
    """Отправляет только идентификатор в две разные постоянные очереди."""
    from app.infrastructure.queue import CeleryPublisher, make_celery

    celery = make_celery(settings)
    sent = []
    monkeypatch.setattr(celery, "send_task", lambda *args, **kwargs: sent.append(kwargs))
    publisher = CeleryPublisher(celery, settings.queue_wait_seconds)
    publisher.publish("one")
    publisher.publish("two", spreadsheet=True)
    assert [e["queue"] for e in sent] == [settings.queue_name, settings.excel_queue_name]
    assert [e["args"] for e in sent] == [["one"], ["two"]]
    assert all(q.durable for q in celery.conf.task_queues)
    with pytest.raises(ValueError):
        make_celery(settings.model_copy(update={"excel_queue_name": settings.queue_name}))


@pytest.mark.real
@pytest.mark.parametrize(
    ("case", "mode", "unchanged", "changed"),
    [
        (
            1,
            "aligned",
            [(k, k) for k in ("A1", "B1", "C1", "A2", "A3", "A4")],
            [(k, k) for k in ("B2", "B3", "B4", "C2", "C3", "C4")],
        ),
        (
            2,
            "aligned",
            [("A1", "A1"), ("B1", "C1"), ("A2", "A2"), ("A3", "A3")],
            [("B2", "C2"), ("B3", "C3"), (None, "B1"), (None, "B2"), (None, "B3")],
        ),
        (3, "aligned", [(k, k) for k in ("A1", "B1", "A2", "B2")], []),
        (4, "coordinate", [("A3", "A3")], [("A1", "A1"), ("A2", "A2")]),
        (5, "coordinate", [("A3", "A3")], [("A1", "A1"), ("A2", "A2")]),
    ],
)
def test_independent_review_cases(excel, settings, case, mode, unchanged, changed):
    """Сверяет сценарии README в обоих направлениях, не используя исходные ошибочные отчёты."""
    from app.domain.spreadsheet import compare_sheets

    folder = SAMPLES / "excel-review-cases" / str(case)
    files = [folder / "old.xlsx", folder / "new.xlsx"]
    (a,), (b,) = read_pair(files, settings)
    source, target = [load_workbook(p).active for p in files]
    client, service, _ = excel

    def side(tab, address):
        """Берёт тип и содержимое непосредственно из независимого читателя."""
        if address:
            c = tab[address]
            return address, {"s": "text", "n": "number"}[c.data_type], str(c.value)
        return None

    def fact(cell):
        """Оставляет все сравниваемые поля одной стороны HTTP-записи."""
        return (cell["address"], cell["type"], cell["value"]) if cell else None

    for order in (1, -1):
        left, right = (a, b)[::order]
        old, new = (source, target)[::order]
        result = compare_sheets(left, right)
        assert result.mode == mode
        assert Counter(result.equal_pairs) == Counter(pair[::order] for pair in unchanged)
        for x, y in result.equal_pairs:
            assert old[x].value == new[y].value
            assert left.cells[x].comparison_key == right.cells[y].comparison_key
        expected = Counter()
        for pair in changed:
            x, y = pair[::order]
            kind = "changed" if x and y else "added" if y else "removed"
            expected[kind, side(old, x), side(new, y)] += 1
        response = submit(client, files[::order])
        assert response.status_code == 202
        job_id = response.json()["id"]
        service.process(job_id)
        url = ROUTE + "/" + job_id
        summary = client.get(url + "/result").raise_for_status().json()
        assert summary["sheets"][0]["mode"] == mode
        assert summary["statistics"]["total"] == len(changed)
        assert summary["statistics"]["equal"] == len(unchanged)
        actual = collect(client, url)["sheets"][0]["differences"]
        assert Counter((d["kind"], fact(d["old"]), fact(d["new"])) for d in actual) == expected
        report = client.get(url + "/report").raise_for_status().content
        pages = PdfReader(io.BytesIO(report)).pages
        assert ("Сравнение по адресам ячеек" in pages[0].extract_text()) == (mode == "coordinate")
        assert client.delete(url).status_code == 204
