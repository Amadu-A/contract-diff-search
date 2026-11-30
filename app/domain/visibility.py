# app/domain/visibility.py
"""Единая политика видимости предупреждений для выдачи и всех экспортных форматов."""

from app.domain.models import Difference


def is_unverified(item: Difference | dict) -> bool:
    """Относит к предупреждениям все активные неподтверждённые события, включая гипотезы ИИ."""
    values = item if isinstance(item, dict) else vars(item)
    return values.get("active", True) and (
        values.get("status") in {"unverified", "ambiguous", "needs_review"}
        or values.get("category") in {"unverified_region", "ambiguous_match"}
    )


def is_important(item: Difference | dict) -> bool:
    """Сохраняет содержательную рукописную оговорку видимой без подтверждения её текста."""
    values = item if isinstance(item, dict) else vars(item)
    return values.get("active", True) and "handwritten_content" in values.get("subcategories", [])


def visible(item: Difference | dict, show_unverified: bool = True) -> bool:
    """Скрытие не меняет статус, статистику или исходное содержание документа."""
    values = item if isinstance(item, dict) else vars(item)
    return values.get("active", True) and (
        show_unverified or is_important(item) or not is_unverified(item)
    )


def uncertainty_ids(differences: list[Difference]) -> set[str]:
    """Считает одну причину покрытия один раз при нескольких локальных проявлениях."""
    return {d.uncertainty_id or d.id for d in differences if is_unverified(d)}
