# app/infrastructure/visual_compare.py
"""Измеряет локальное сходство графики без принятия бизнес-решения о равенстве."""

import math
import re
from functools import lru_cache
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

from app.domain.matching import project_region
from app.domain.models import DocumentVersion, ElementMatch, PageAlignment, VisualRegion
from app.infrastructure.graphics import printed_image, ssim
from app.infrastructure.pdf import render_page


def _bounds(element, page):
    """Возвращает прямоугольник реальных слов только заданной страницы."""
    areas = [w.region for w in element.words if w.region.page == page]
    return (
        VisualRegion(
            page,
            min(r.x0 for r in areas),
            min(r.y0 for r in areas),
            max(r.x1 for r in areas),
            max(r.y1 for r in areas),
        )
        if areas
        else None
    )


def _intersection(a, b):
    """Оценивает пересечение двух фактических прямоугольников."""
    return max(0, min(a.x1, b.x1) - max(a.x0, b.x0)) * max(0, min(a.y1, b.y1) - max(a.y0, b.y0))


def _same_ink(a, b):
    """Проверяет обе стороны штрихов локально, не используя среднее сходство страницы."""
    if not a.size or a.shape != b.shape:
        return False
    left, right = (a < 170).astype(np.uint8), (b < 170).astype(np.uint8)
    if min(left.sum(), right.sum()) < 8:
        return False

    def holes(ink):
        """Не позволяет допуску толщины штриха закрыть изменившуюся петлю цифры или буквы."""
        contours, hierarchy = cv2.findContours(ink, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
        return (
            sum(
                cv2.contourArea(contour) >= 1
                for i, contour in enumerate(contours)
                if hierarchy[0, i, 3] >= 0
            )
            if hierarchy is not None
            else 0
        )

    if holes(left) != holes(right):
        return False
    kernel = np.ones((3, 3), np.uint8)
    mismatch = (
        (left & (1 - cv2.dilate(right, kernel))) | (right & (1 - cv2.dilate(left, kernel)))
    ).astype(np.uint8)
    _, _, stats, _ = cv2.connectedComponentsWithStats(mismatch, 8)
    return (
        int(stats[1:, cv2.CC_STAT_AREA].max(initial=0)) <= 5
        and mismatch.sum() / max(left.sum(), right.sum()) < 0.015
    )


class ImageComparer:
    """Проверяет pHash-кандидатов SSIM после приведения к единому масштабу."""

    def measure(self, old: DocumentVersion, new: DocumentVersion) -> dict[tuple[str, str], float]:
        """Возвращает ограниченный набор измерений; высокий SSIM не скрывает локальную правку."""
        result = {}
        if any(p.mode in {"scanned", "mixed", "visual_ocr"} for p in old.pages) and any(
            p.mode in {"scanned", "mixed", "visual_ocr"} for p in new.pages
        ):
            self._register(old, new)
        for a in old.graphics:
            candidates = sorted(
                new.graphics,
                key=lambda b: (int(a.perceptual_hash, 16) ^ int(b.perceptual_hash, 16)).bit_count(),
            )[:8]
            for b in candidates:
                if (int(a.perceptual_hash, 16) ^ int(b.perceptual_hash, 16)).bit_count() <= 16:
                    with Image.open(a.image) as first, Image.open(b.image) as second:
                        result[(a.id, b.id)] = ssim(first, second)
        return result

    def _register(self, old, new):
        """Находит однозначные пары страниц по ORB/RANSAC с контролем масштаба и распределения опор."""
        cv2.setNumThreads(1)
        new.visual_matches = []
        new.page_alignments = []
        versions = {"old": old, "new": new}

        @lru_cache(maxsize=4)
        def gray(side, number, ink=False):
            """Ограничивает число одновременно хранимых растров и не меняет PDF."""
            version = versions[side]
            page = version.pages[number - 1]
            image = render_page(
                Path(version.pdf), number, min(2, 1800 / max(page.width, page.height))
            )
            try:
                if ink:
                    rgb = np.asarray(image.convert("RGB"), dtype=np.int16)
                    return (
                        (rgb[:, :, 2] > rgb[:, :, 0] + 22)
                        & (rgb[:, :, 2] > rgb[:, :, 1] + 10)
                        & (rgb[:, :, 0] < 225)
                    ).astype(np.uint8) * 255
                clean = printed_image(image)
                try:
                    return np.array(clean.convert("L"))
                finally:
                    clean.close()
            finally:
                image.close()

        orb = cv2.ORB_create(nfeatures=4000, fastThreshold=12, edgeThreshold=15)
        features = {}
        for side, version in versions.items():
            for page in version.pages:
                keypoints, descriptors = orb.detectAndCompute(gray(side, page.number), None)
                features[side, page.number] = (np.float32([p.pt for p in keypoints]), descriptors)
        page_words = {}
        for side, version in versions.items():
            for page in version.pages:
                page_words[side, page.number] = {
                    w.text.casefold()
                    for e in version.elements
                    for w in e.words
                    if w.region.page == page.number and len(w.text) >= 4
                }
        proposals = []
        for a in old.pages:
            source, first = features["old", a.number]
            if first is None:
                continue
            ranked = sorted(
                new.pages,
                key=lambda b: (
                    -len(page_words["old", a.number] & page_words["new", b.number])
                    / max(1, len(page_words["old", a.number] | page_words["new", b.number]))
                ),
            )
            candidate_pages = {b.number for b in ranked[:6]}
            for b in new.pages:
                # Глобальные текстовые кандидаты находят страницы и после больших вставок.
                if (
                    len(new.pages) > 12
                    and abs(a.number - b.number) > 3
                    and b.number not in candidate_pages
                ):
                    continue
                target, second = features["new", b.number]
                if second is None:
                    continue
                pairs = [
                    m
                    for pair in cv2.BFMatcher(cv2.NORM_HAMMING).knnMatch(first, second, k=2)
                    if len(pair) == 2
                    for m, n in [pair]
                    if m.distance < 0.7 * n.distance
                ]
                if len(pairs) < 40:
                    continue
                aa = np.float32([source[m.queryIdx] for m in pairs])
                bb = np.float32([target[m.trainIdx] for m in pairs])
                matrix, mask = cv2.estimateAffine2D(
                    aa,
                    bb,
                    method=cv2.RANSAC,
                    ransacReprojThreshold=3,
                    maxIters=2500,
                    confidence=0.995,
                )
                if matrix is None:
                    continue
                keep = mask.ravel().astype(bool)
                count = int(keep.sum())
                quality = count / len(pairs)
                image_a, image_b = gray("old", a.number), gray("new", b.number)
                spread = np.ptp(aa[keep], axis=0) / np.array([image_a.shape[1], image_a.shape[0]])
                scale = math.hypot(matrix[0, 0], matrix[1, 0])
                axes = matrix[:, :2]
                shear = abs(float(axes[:, 0] @ axes[:, 1])) / max(
                    1e-9, float(np.linalg.norm(axes[:, 0]) * np.linalg.norm(axes[:, 1]))
                )
                angle = abs(math.degrees(math.atan2(matrix[1, 0], matrix[0, 0])))
                error = float(
                    np.median(
                        np.linalg.norm(aa[keep] @ matrix[:, :2].T + matrix[:, 2] - bb[keep], axis=1)
                    )
                )
                if (
                    count < 35
                    or quality < 0.45
                    or min(spread) < 0.35
                    or np.prod(spread) < 0.2
                    or not 0.8 < scale < 1.25
                    or angle > 6
                    or np.linalg.det(axes) <= 0
                    or shear > 0.03
                    or error > 2
                ):
                    continue
                sx, sy = image_a.shape[1] / a.width, image_a.shape[0] / a.height
                tx, ty = image_b.shape[1] / b.width, image_b.shape[0] / b.height
                values = (
                    matrix[0, 0] * sx / tx,
                    matrix[0, 1] * sy / tx,
                    matrix[0, 2] / tx,
                    matrix[1, 0] * sx / ty,
                    matrix[1, 1] * sy / ty,
                    matrix[1, 2] / ty,
                )
                proposals.append(
                    (
                        count,
                        PageAlignment(
                            a.number,
                            b.number,
                            tuple(float(x) for x in values),
                            count,
                            quality,
                            error,
                        ),
                        matrix,
                    )
                )
        accepted = []
        for count, alignment, matrix in sorted(proposals, key=lambda x: -x[0]):
            competitors = [
                n
                for n, p, _ in proposals
                if p is not alignment
                and (p.old_page == alignment.old_page or p.new_page == alignment.new_page)
            ]
            if competitors and count < max(competitors) * 1.35:
                continue
            if any(
                p.old_page == alignment.old_page or p.new_page == alignment.new_page
                for p in accepted
            ):
                continue
            accepted.append(alignment)
            image_a, image_b = gray("old", alignment.old_page), gray("new", alignment.new_page)
            aligned = cv2.warpAffine(
                image_b,
                matrix,
                (image_a.shape[1], image_a.shape[0]),
                flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP,
                borderValue=255,
            )
            self._text_matches(old, new, alignment, image_a, aligned)
            ink_a, ink_b = (
                gray("old", alignment.old_page, True),
                gray("new", alignment.new_page, True),
            )
            ink_aligned = cv2.warpAffine(
                ink_b,
                matrix,
                (ink_a.shape[1], ink_a.shape[0]),
                flags=cv2.INTER_NEAREST | cv2.WARP_INVERSE_MAP,
                borderValue=0,
            )
            self._graphic_matches(old, new, alignment, ink_a, ink_aligned)
        new.page_alignments = accepted
        gray.cache_clear()

    def _graphic_matches(self, old, new, alignment, first, second):
        """Сравнивает чернила в соответствующих областях; отсутствие OCR здесь не используется."""
        page = old.pages[alignment.old_page - 1]
        sx, sy = first.shape[1] / page.width, first.shape[0] / page.height
        for graphic in new.graphics:
            if graphic.region.page != alignment.new_page:
                continue
            area = project_region(graphic.region, [alignment], True)
            x0, y0 = int(area.x0 * sx), int(area.y0 * sy)
            x1, y1 = int(area.x1 * sx) + 1, int(area.y1 * sy) + 1
            if 0 <= x0 < x1 <= first.shape[1] and 0 <= y0 < y1 <= first.shape[0]:
                original = first[y0:y1, x0:x1]
                changed = second[y0:y1, x0:x1]
                graphic.registered_absence = bool(
                    (changed > 0).sum() > 80
                    and (original > 0).sum() <= max(5, (changed > 0).sum() * 0.005)
                )
        for a in old.graphics:
            if a.region.page != alignment.old_page:
                continue
            projected = project_region(a.region, [alignment])
            candidates = [
                b
                for b in new.graphics
                if b.region.page == alignment.new_page
                and a.kind == b.kind
                and _intersection(projected, b.region)
                > 0.6
                * min(
                    (projected.x1 - projected.x0) * (projected.y1 - projected.y0),
                    (b.region.x1 - b.region.x0) * (b.region.y1 - b.region.y0),
                )
            ]
            if len(candidates) != 1:
                continue
            b = candidates[0]
            inverse = project_region(b.region, [alignment], True)
            x0, y0 = (
                max(0, int(min(a.region.x0, inverse.x0) * sx) - 3),
                max(0, int(min(a.region.y0, inverse.y0) * sy) - 3),
            )
            x1, y1 = (
                min(first.shape[1], int(max(a.region.x1, inverse.x1) * sx) + 4),
                min(first.shape[0], int(max(a.region.y1, inverse.y1) * sy) + 4),
            )
            left, right = 255 - first[y0:y1, x0:x1], 255 - second[y0:y1, x0:x1]
            same = _same_ink(left, right)
            if not same and min(left.shape) >= 12:
                try:
                    score, adjust = cv2.findTransformECC(
                        left.astype(np.float32) / 255,
                        right.astype(np.float32) / 255,
                        np.eye(2, 3, dtype=np.float32),
                        cv2.MOTION_AFFINE,
                        (cv2.TERM_CRITERIA_COUNT | cv2.TERM_CRITERIA_EPS, 50, 1e-5),
                    )
                    corners = np.float32(
                        [
                            [0, 0],
                            [left.shape[1], 0],
                            [0, left.shape[0]],
                            [left.shape[1], left.shape[0]],
                        ]
                    )
                    if (
                        score > 0.9
                        and np.linalg.norm(
                            corners @ adjust[:, :2].T + adjust[:, 2] - corners, axis=1
                        ).max()
                        < 6
                    ):
                        warped = cv2.warpAffine(
                            right,
                            adjust,
                            (left.shape[1], left.shape[0]),
                            flags=cv2.INTER_NEAREST | cv2.WARP_INVERSE_MAP,
                            borderValue=255,
                        )
                        same = _same_ink(left, warped)
                except cv2.error:
                    pass
            new.visual_matches.append(
                ElementMatch(
                    [a.id],
                    [b.id],
                    "image_graphic_same" if same else "image_graphic",
                    alignment.confidence,
                )
            )

    def _text_matches(self, old, new, alignment, first, second):
        """Сопоставляет области геометрически и подтверждает совпадение только по каждому локальному слову."""
        left = [(e, _bounds(e, alignment.old_page)) for e in old.elements]
        right = [(e, _bounds(e, alignment.new_page)) for e in new.elements]
        groups = []
        for a, area in left:
            if area is None:
                continue
            projected = project_region(area, [alignment])
            candidates = [
                b
                for b, box in right
                if box
                and a.kind == b.kind
                and (
                    not a.attributes.get("party")
                    or not b.attributes.get("party")
                    or a.attributes["party"] == b.attributes["party"]
                )
                and _intersection(projected, box)
                > 0.65
                * min(
                    (projected.x1 - projected.x0) * (projected.y1 - projected.y0),
                    (box.x1 - box.x0) * (box.y1 - box.y0),
                )
            ]
            if candidates:
                groups.append(([a], candidates))
        merged = []
        for aa, bb in groups:
            old_ids, new_ids = {e.id for e in aa}, {e.id for e in bb}
            connected = [
                g
                for g in merged
                if old_ids & {e.id for e in g[0]} or new_ids & {e.id for e in g[1]}
            ]
            for group in connected:
                aa = list({e.id: e for e in aa + group[0]}.values())
                bb = list({e.id: e for e in bb + group[1]}.values())
                merged.remove(group)
            merged.append((aa, bb))
        page = old.pages[alignment.old_page - 1]
        sx, sy = first.shape[1] / page.width, first.shape[0] / page.height
        for aa, bb in merged:
            old_sections = {e.section for e in aa if e.section}
            new_sections = {e.section for e in bb if e.section}
            if old_sections and new_sections and old_sections != new_sections:
                continue
            areas = [w.region for e in aa for w in e.words if w.region.page == alignment.old_page]
            areas += [
                project_region(w.region, [alignment], True)
                for e in bb
                for w in e.words
                if w.region.page == alignment.new_page
            ]
            x0 = max(0, int(min(r.x0 for r in areas) * sx) - 2)
            y0 = max(0, int(min(r.y0 for r in areas) * sy) - 2)
            x1 = min(first.shape[1], int(max(r.x1 for r in areas) * sx) + 3)
            y1 = min(first.shape[0], int(max(r.y1 for r in areas) * sy) + 3)
            local_second = second[y0:y1, x0:x1]
            if min(local_second.shape) >= 12:
                try:
                    score, correction = cv2.findTransformECC(
                        first[y0:y1, x0:x1].astype(np.float32) / 255,
                        local_second.astype(np.float32) / 255,
                        np.eye(2, 3, dtype=np.float32),
                        cv2.MOTION_AFFINE,
                        (cv2.TERM_CRITERIA_COUNT | cv2.TERM_CRITERIA_EPS, 40, 1e-5),
                    )
                    corners = np.float32([[0, 0], [x1 - x0, 0], [0, y1 - y0], [x1 - x0, y1 - y0]])
                    shifts = np.linalg.norm(
                        corners @ correction[:, :2].T + correction[:, 2] - corners, axis=1
                    )
                    if (
                        score > 0.85
                        and max(shifts) < 5
                        and np.max(np.abs(correction[:, :2] - np.eye(2))) < 0.02
                    ):
                        refined = cv2.warpAffine(
                            local_second,
                            correction,
                            (x1 - x0, y1 - y0),
                            flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP,
                            borderValue=255,
                        )
                    else:
                        refined = local_second
                except cv2.error:
                    refined = local_second
            else:
                refined = local_second
            local_origin = (x0, y0)
            same = True
            word_mask = np.zeros(refined.shape, dtype=np.uint8)
            if any(
                w.region.page != (alignment.old_page if e in aa else alignment.new_page)
                for e in aa + bb
                for w in e.words
            ):
                same = False
            for area in areas:
                x0, y0 = max(0, int(area.x0 * sx) - 1), max(0, int(area.y0 * sy) - 1)
                x1, y1 = (
                    min(first.shape[1], int(area.x1 * sx) + 2),
                    min(first.shape[0], int(area.y1 * sy) + 2),
                )
                ox, oy = local_origin
                ax, ay = max(0, x0 - ox), max(0, y0 - oy)
                bx, by = min(refined.shape[1], x1 - ox), min(refined.shape[0], y1 - oy)
                word_mask[
                    max(0, ay - 1) : min(refined.shape[0], by + 1),
                    max(0, ax - 1) : min(refined.shape[1], bx + 1),
                ] = 1
                original = first[y0:y1, x0:x1]
                candidate = refined[ay:by, ax:bx]
                agreed = _same_ink(original, candidate)
                if not agreed and original.size:
                    rx, ry = max(0, ax - 3), max(0, ay - 3)
                    search = refined[
                        ry : min(refined.shape[0], by + 3), rx : min(refined.shape[1], bx + 3)
                    ]
                    if (
                        search.shape[0] >= original.shape[0]
                        and search.shape[1] >= original.shape[1]
                    ):
                        _, _, _, location = cv2.minMaxLoc(
                            cv2.matchTemplate(255 - search, 255 - original, cv2.TM_CCORR_NORMED)
                        )
                        dx, dy = location
                        agreed = _same_ink(
                            original,
                            search[dy : dy + original.shape[0], dx : dx + original.shape[1]],
                        )
                if not agreed:
                    same = False
                else:
                    checked = VisualRegion(alignment.old_page, x0 / sx, y0 / sy, x1 / sx, y1 / sy)
                    new.visual_matches.append(
                        ElementMatch(
                            [e.id for e in aa],
                            [e.id for e in bb],
                            "image_word_same",
                            alignment.confidence,
                            old_regions=[checked],
                            new_regions=[project_region(checked, [alignment])],
                        )
                    )
            if same:
                x0 = max(0, int(min(r.x0 for r in areas) * sx) - 1)
                y0 = max(0, int(min(r.y0 for r in areas) * sy) - 1)
                x1 = min(first.shape[1], int(max(r.x1 for r in areas) * sx) + 2)
                y1 = min(first.shape[0], int(max(r.y1 for r in areas) * sy) + 2)
                ox, oy = local_origin
                original = first[oy : oy + refined.shape[0], ox : ox + refined.shape[1]].copy()
                outside = refined.copy()
                original[word_mask > 0] = outside[word_mask > 0] = 255
                if np.any(original < 170) or np.any(outside < 170):
                    same = _same_ink(original, outside)
            # Разное числовое чтение требует перечитывания независимо от уверенности OCR.
            if re.findall(r"\d+", " ".join(e.text for e in aa)) != re.findall(
                r"\d+", " ".join(e.text for e in bb)
            ):
                same = False
            if not same and {e.section for e in aa if e.section} != {
                e.section for e in bb if e.section
            }:
                continue
            new.visual_matches.append(
                ElementMatch(
                    [e.id for e in aa],
                    [e.id for e in bb],
                    "image_registration_same" if same else "image_registration",
                    alignment.confidence,
                )
            )
