# app/infrastructure/graphics.py
"""Локальная графика: цветные печати, pHash, геометрия и SSIM после масштаба."""

import hashlib
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from scipy import ndimage
from scipy.fft import dctn

from app.domain.models import GraphicElement, VisualRegion


def printed_image(image: Image.Image) -> Image.Image:
    """Удаляет цветные чернила только из OCR-копии, сохраняя чёрную печать и оригинал."""
    rgb = np.array(image.convert("RGB"), dtype=np.int16)
    ink = (
        (rgb[:, :, 2] > rgb[:, :, 0] + 18)
        & (rgb[:, :, 2] > rgb[:, :, 1] + 8)
        & (rgb[:, :, 0] < 225)
    )
    rgb[ink] = 255
    return Image.fromarray(rgb.astype(np.uint8))


def fingerprint(image: Image.Image) -> tuple[str, str]:
    """Даёт точный пиксельный SHA256 и DCT pHash для поиска кандидатов."""
    normalized = image.convert("RGB")
    digest = hashlib.sha256(normalized.tobytes() + str(normalized.size).encode()).hexdigest()
    thumb = image.convert("L").resize((32, 32), Image.Resampling.LANCZOS)
    spectrum = dctn(np.asarray(thumb, dtype=float), norm="ortho")[:8, :8]
    median = np.median(spectrum.ravel()[1:])
    bits = spectrum > median
    value = sum(int(b) << i for i, b in enumerate(bits.ravel()))
    normalized.close()
    thumb.close()
    return digest, f"{value:016x}"


def ssim(first: Image.Image, second: Image.Image) -> float:
    """Сравнивает выровненные по масштабу локальные области, сохраняя чувствительность к мелким деталям."""
    a = np.asarray(first.convert("L").resize((256, 256)), dtype=float)
    b = np.asarray(second.convert("L").resize((256, 256)), dtype=float)
    ma, mb = ndimage.gaussian_filter(a, 1.5), ndimage.gaussian_filter(b, 1.5)
    va = ndimage.gaussian_filter(a * a, 1.5) - ma * ma
    vb = ndimage.gaussian_filter(b * b, 1.5) - mb * mb
    cov = ndimage.gaussian_filter(a * b, 1.5) - ma * mb
    value = ((2 * ma * mb + 6.5025) * (2 * cov + 58.5225)) / (
        (ma * ma + mb * mb + 6.5025) * (va + vb + 58.5225)
    )
    return float(value.mean())


def _ink_objects(
    mask: np.ndarray, boxes: list[tuple[int, int, int, int]]
) -> list[tuple[tuple[int, int, int, int], str]]:
    """Отделяет круглые объекты и соседние строки рукописи по форме, без словаря договоров."""
    h, w = mask.shape
    factor = min(1, 1400 / max(h, w))
    reduced = cv2.resize(
        mask.astype(np.uint8) * 255,
        (max(1, int(w * factor)), max(1, int(h * factor))),
        interpolation=cv2.INTER_NEAREST,
    )
    circles = cv2.HoughCircles(
        reduced,
        cv2.HOUGH_GRADIENT,
        dp=1.5,
        minDist=max(30, int(w * factor * 0.1)),
        param1=80,
        param2=28,
        minRadius=max(8, int(w * factor * 0.035)),
        maxRadius=max(10, int(w * factor * 0.16)),
    )
    distance = cv2.distanceTransform(1 - (reduced > 0).astype(np.uint8), cv2.DIST_L2, 3)
    rounds = []
    if circles is not None:
        for x, y, r in circles[0]:
            if x - r < 0 or y - r < 0 or x + r >= reduced.shape[1] or y + r >= reduced.shape[0]:
                continue
            angles = np.linspace(0, 2 * np.pi, 128, endpoint=False)
            xx = (x + r * np.cos(angles)).astype(int)
            yy = (y + r * np.sin(angles)).astype(int)
            if (distance[yy, xx] < 3).mean() >= 0.75:
                rounds.append((x / factor, y / factor, r / factor))
    notes = []
    for x, y, r in rounds:
        fragments = [
            b
            for b in boxes
            if x + r * 0.7 < (b[0] + b[2]) / 2 < x + r * 4.5
            and y - r * 0.5 < b[1] < y + r * 1.6
            and b[3] - b[1] < h * 0.08
        ]
        bands = []
        for box in sorted(fragments, key=lambda b: (b[1] + b[3]) / 2):
            center = (box[1] + box[3]) / 2
            band = next(
                (
                    row
                    for row in bands
                    if abs(center - np.mean([(b[1] + b[3]) / 2 for b in row])) < h * 0.018
                ),
                None,
            )
            if band is None:
                bands.append([box])
            else:
                band.append(box)
        wide = [row for row in bands if max(b[2] for b in row) - min(b[0] for b in row) > w * 0.12]
        if len(wide) >= 2:
            parts = [b for row in wide for b in row]
            notes.append(
                (
                    max(0, int(min(x - r * 1.15, min(b[0] for b in parts)) - w * 0.01)),
                    max(0, int(min(b[1] for b in parts) - h * 0.02)),
                    w,  # Последние отдельные цифры строки могут не пройти размерный фильтр компонент.
                    min(h, int(max(b[3] for b in parts) + h * 0.02)),
                )
            )
    groups = []
    used = set()
    for x, y, r in rounds:
        envelope = (x - r * 1.3, y - r * 1.5, x + r * 1.3, y + r * 1.35)
        members = [
            (i, b)
            for i, b in enumerate(boxes)
            if min(b[2], envelope[2]) > max(b[0], envelope[0])
            and min(b[3], envelope[3]) > max(b[1], envelope[1])
            and min(b[2] - b[0], b[3] - b[1]) > 0
            and (min(b[2], envelope[2]) - max(b[0], envelope[0]))
            * (min(b[3], envelope[3]) - max(b[1], envelope[1]))
            / ((b[2] - b[0]) * (b[3] - b[1]))
            > 0.35
        ]
        if members:
            used.update(i for i, b in members)
            groups.append(
                (
                    (
                        min(b[0] for i, b in members),
                        min(b[1] for i, b in members),
                        max(b[2] for i, b in members),
                        max(b[3] for i, b in members),
                    ),
                    "signature_seal",
                )
            )
    for i, box in enumerate(boxes):
        if i in used or any(
            box[0] >= n[0] and box[1] >= n[1] and box[2] <= n[2] and box[3] <= n[3] for n in notes
        ):
            continue
        if any(
            box[0] >= b[0] and box[1] >= b[1] and box[2] <= b[2] and box[3] <= b[3] and box != b
            for b in boxes
        ):
            continue
        groups.append((box, "signature"))
    groups.extend((note, "handwritten_content") for note in notes)
    return groups


def extract_blue_graphics(
    image: Image.Image, page: int, width: float, height: float, output: Path
) -> list[GraphicElement]:
    """Выделяет локальные цветные объекты скана; целая страница не считается печатью."""
    rgb = np.asarray(image.convert("RGB"), dtype=np.int16)
    mask = (
        (rgb[:, :, 2] > rgb[:, :, 0] + 22)
        & (rgb[:, :, 2] > rgb[:, :, 1] + 10)
        & (rgb[:, :, 0] < 225)
    )
    joined = ndimage.binary_dilation(mask, iterations=max(2, int(image.width / 200)))
    labels, _ = ndimage.label(joined)
    result = []
    boxes = []
    for slices in ndimage.find_objects(labels):
        if slices is None:
            continue
        ys, xs = slices
        if (xs.stop - xs.start) < image.width * 0.025 or (
            ys.stop - ys.start
        ) < image.height * 0.015:
            continue
        if int(mask[slices].sum()) < 80:
            continue
        boxes.append((xs.start, ys.start, xs.stop, ys.stop))
    for (x0, y0, x1, y1), kind in _ink_objects(mask, boxes):
        crop = image.crop((x0, y0, x1, y1))
        file = output / f"graphic-{page}-{len(result)}.png"
        crop.save(file)
        digest, phash = fingerprint(crop)
        crop.close()
        result.append(
            GraphicElement(
                f"G{page}-{len(result)}",
                VisualRegion(
                    page,
                    x0 * width / image.width,
                    y0 * height / image.height,
                    x1 * width / image.width,
                    y1 * height / image.height,
                ),
                digest,
                phash,
                str(file),
                "Рукописная отметка, возможная содержательная оговорка"
                if kind == "handwritten_content"
                else "Цветная печать / рукописная подпись; содержимое требует визуальной проверки",
                0.5 if kind == "handwritten_content" else 1.0,
                kind,
            )
        )
    return result


def extract_unknown_graphics(
    image: Image.Image,
    words: list[dict],
    known: list[GraphicElement],
    page: int,
    width: float,
    height: float,
    output: Path,
) -> list[GraphicElement]:
    """Учитывает чёрную графику и рукопись вне распознанных слов как непроверенные объекты."""
    reduced = image.convert("L")
    reduced.thumbnail((1000, 1400))
    mask = np.asarray(reduced) < 150
    scale_x, scale_y = reduced.width / width, reduced.height / height
    for box in [w["box"] for w in words] + [
        (g.region.x0, g.region.y0, g.region.x1, g.region.y1) for g in known
    ]:
        x0, y0, x1, y1 = box
        mask[
            max(0, int(y0 * scale_y) - 2) : min(mask.shape[0], int(y1 * scale_y) + 3),
            max(0, int(x0 * scale_x) - 2) : min(mask.shape[1], int(x1 * scale_x) + 3),
        ] = False
    border = max(2, int(reduced.width * 0.025))
    mask[:border] = False
    mask[-border:] = False
    mask[:, :border] = False
    mask[:, -border:] = False
    horizontal = ndimage.binary_opening(mask, structure=np.ones((1, max(20, reduced.width // 10))))
    vertical = ndimage.binary_opening(mask, structure=np.ones((max(20, reduced.height // 10), 1)))
    mask &= ~(horizontal | vertical)
    components, _ = ndimage.label(mask)
    sizes = np.bincount(components.ravel())
    mask &= sizes[components] >= 8
    clusters, _ = ndimage.label(ndimage.binary_dilation(mask, iterations=5))
    result = []
    for area in ndimage.find_objects(clusters):
        if area is None:
            continue
        ys, xs = area
        if int(mask[area].sum()) < 70 or xs.stop - xs.start < 20 or ys.stop - ys.start < 12:
            continue
        if (xs.stop - xs.start) * (ys.stop - ys.start) > reduced.width * reduced.height * 0.25:
            continue
        region = VisualRegion(
            page, xs.start / scale_x, ys.start / scale_y, xs.stop / scale_x, ys.stop / scale_y
        )
        crop = image.crop(
            (
                int(region.x0 * image.width / width),
                int(region.y0 * image.height / height),
                int(region.x1 * image.width / width),
                int(region.y1 * image.height / height),
            )
        )
        file = output / f"unknown-{page}-{len(result)}.png"
        crop.save(file)
        digest, phash = fingerprint(crop)
        crop.close()
        result.append(
            GraphicElement(
                f"U{page}-{len(result)}",
                region,
                digest,
                phash,
                str(file),
                "Нераспознанная графика, рукопись или текст: требуется ручная проверка",
                0.5,
            )
        )
    reduced.close()
    return result
