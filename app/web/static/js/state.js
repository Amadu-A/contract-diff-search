// app/web/static/js/state.js
/** Чистые правила валидации файлов и переходов состояния для UI и unit-тестов. */
export function fileError(file, maxMb) {
  if (!file) return 'Выберите файл';
  if (!/\.(doc|docx|pdf|xlsx)$/i.test(file.name)) return 'Поддерживаются DOC, DOCX, PDF и XLSX';
  if (file.size <= 0) return 'Файл пуст';
  if (file.size > maxMb * 1024 * 1024) return `Файл больше ${maxMb} МБ`;
  return '';
}

/** Конечное состояние останавливает polling, включая ошибки и отмену. */
export function terminalStatus(status) {
  return ['completed', 'completed_with_warnings', 'failed', 'cancelled', 'expired'].includes(status);
}

/** Ограничивает страницу реальным диапазоном документа. */
export function boundedPage(value, total) {
  const parsed = Number.parseInt(value, 10);
  return Math.min(Math.max(Number.isFinite(parsed) ? parsed : 1, 1), Math.max(1, total));
}

/** Объясняет категорию в списке без изменения машинного контракта API. */
export function categoryLabel(category) {
  return ({number_modified:'Число',text_modified:'Текст',text_added:'Добавлено',text_deleted:'Удалено',
    text_moved:'Перемещено',numbering_changed:'Нумерация',formatting_changed:'Оформление',
    table_modified:'Таблица',table_structure_changed:'Структура таблицы',structure_changed:'Структура',
    graphic_added:'Графика',graphic_deleted:'Графика',graphic_modified:'Графика',graphic_moved:'Графика',
    ambiguous_match:'Неоднозначно',unverified_region:'Не проверено',ai_contradiction:'Противоречие ИИ'})[category] || category;
}
/** Проверяет предупреждение без изменения данных, их статусов и покрытия. */
export function isUnverified(item) {
  return item.active !== false && (['unverified','ambiguous','needs_review'].includes(item.status) || ['unverified_region','ambiguous_match'].includes(item.category));
}

/** Применяет только визуальную настройку; подтверждённые изменения всегда остаются. */
export function visibleDifference(item, showUnverified = true) {
  return item.active !== false && (showUnverified || item.subcategories?.includes('handwritten_content') || !isUnverified(item));
}

/** Начальный список содержит только содержательные изменения; общая статистика полная. */
export const defaultCategories = ['number_modified','text_modified','text_added','text_deleted','table_modified'];

/** Общие параметры списка и отчёта сохраняют несколько категорий и видимость предупреждений. */
export function differenceFilters(categories, status, showUnverified) {
  const query = new URLSearchParams({status, show_unverified: String(showUnverified)});
  categories.forEach(category => query.append('category', category));
  return query;
}
