// app/web/static/js/features/results.js
/** Логические строки, фильтры, отметки и навигация по исходным доказательствам. */
import { apiRequest, apiDownload, jobUrl } from '../api.js';
import { categoryLabel, isUnverified, differenceFilters } from '../state.js';

const labels = {content:'Содержание договора', signatures:'Подписи и печати', other:'Прочие изменения', unverified:'Требуют проверки'};
const buckets = Object.keys(labels);
const defaultBuckets = ['content', 'signatures'];
const causes = {ocr_uncertain:'Распознавание неоднозначно. Требуется проверка',unreadable_image:'Изображение не удалось прочитать',mapping_not_found:'Соответствие фрагментов не установлено',partial_coverage:'Проверена только часть области',unsupported_property:'Свойство невозможно проверить по изображению',model_error:'Ошибка запроса к модели',conflicting_evidence:'Противоречивые результаты проверки',missing_geometry:'Нет надёжной геометрической привязки'};
const node = selector => document.querySelector(selector);
const nodes = selector => [...document.querySelectorAll(selector)];
const rowKey = item => item?.review_id || item?.id;
const confirmationForms = {one:'подтверждённое различие',few:'подтверждённых различия',many:'подтверждённых различий'};
const plural = new Intl.PluralRules('ru');

function valueText(item, side) {
  if (item[`${side}_text`]) return item[`${side}_text`];
  if (isUnverified(item)) return 'Соответствие не установлено';
  return '—';
}

function pagesText(item, side) {
  const pages = item[`${side}_pages`] || [...new Set(item[`${side}_regions`].map(r => r.page))];
  return pages.join(', ') || '—';
}

function shortText(value) {
  // Только предпросмотр в списке. Полное значение доступно в деталях и PDF.
  return value.length > 230 ? `${value.slice(0, 227)}…` : value;
}

export class Results {
  /** Привязывает интерфейс к уже сохранённому результату одного задания. */
  constructor(viewers, onError, onSelect = async () => {}) {
    this.viewers = viewers;
    this.onError = onError;
    this.onSelect = onSelect;
    this.items = [];
    this.index = -1;
    this.generation = 0;
    this.selection = 0;
    this.showUnverified = false;
    this.marked = new Set();
    this.expanded = new Set(['content']);
    this.filtered = {};
    this.ready = false;
    this.downloading = false;
    this.viewers.forEach(viewer => viewer.setVisibility(false));
    node('[data-filter-toggle]').addEventListener('click', () => {
      const filters = node('[data-filters]');
      filters.hidden = !filters.hidden;
      node('[data-filter-toggle]').setAttribute('aria-expanded', String(!filters.hidden));
    });
    for (const filter of nodes('[data-category-filter]')) filter.addEventListener('change', () => {
      if (filter.checked && !['number_modified','text_modified','text_added','text_deleted','table_modified'].includes(filter.value)) {
        if (['unverified_region','ambiguous_match','ai_contradiction'].includes(filter.value)) {
          this.showUnverified = true;
          node('[data-show-unverified-toggle]').checked = true;
          node('[data-bucket-filter][value="unverified"]').checked = true;
          this.expanded.add('unverified');
          this.viewers.forEach(viewer => viewer.setVisibility(true));
        } else {
          node('[data-bucket-filter][value="other"]').checked = true;
          this.expanded.add('other');
        }
      }
      this.load().catch(onError);
    });
    for (const filter of nodes('[data-bucket-filter]')) filter.addEventListener('change', () => {
      if (filter.value === 'unverified') {
        node('[data-show-unverified-toggle]').checked = filter.checked;
        this.showUnverified = filter.checked;
        this.viewers.forEach(viewer => viewer.setVisibility(filter.checked));
        if (!filter.checked && node('[data-status-filter]').value === 'unverified') node('[data-status-filter]').value = '';
      }
      if (filter.checked) this.expanded.add(filter.value);
      this.load().catch(onError);
    });
    node('[data-status-filter]').addEventListener('change', () => {
      if (['unverified','needs_review'].includes(node('[data-status-filter]').value)) {
        node('[data-show-unverified-toggle]').checked = true;
        node('[data-bucket-filter][value="unverified"]').checked = true;
        this.showUnverified = true;
        this.expanded.add('unverified');
        this.viewers.forEach(viewer => viewer.setVisibility(true));
      }
      this.load().catch(onError);
    });
    node('[data-filter-reset]').addEventListener('click', () => { this.resetFilters(); this.load().catch(onError); });
    node('[data-filter-all]').addEventListener('click', () => {
      this.setCategories([]);
      this.setBuckets(this.showUnverified ? buckets : buckets.filter(b => b !== 'unverified'));
      this.expanded.add('other');
      this.load().catch(onError);
    });
    node('[data-load-more]').addEventListener('click', () => this.load(true).catch(onError));
    node('[data-diff-prev]').addEventListener('click', () => this.select(this.index - 1));
    node('[data-diff-next]').addEventListener('click', () => this.select(this.index + 1));
    node('[data-go-region]').addEventListener('click', () => this.select(this.index));
    node('[data-show-unverified]').addEventListener('click', () => {
      node('[data-show-unverified-toggle]').checked = true;
      this.showUnverified = true;
      this.viewers.forEach(viewer => viewer.setVisibility(true));
      node('[data-status-filter]').value = 'unverified';
      this.setCategories([]);
      this.setBuckets(['unverified']);
      this.expanded.add('unverified');
      node('[data-filters]').hidden = false;
      node('[data-filter-toggle]').setAttribute('aria-expanded', 'true');
      this.load().catch(onError);
    });
    node('[data-export-marked]').addEventListener('click', () => this.downloadMarked().catch(onError));
  }

  setCategories(categories) {
    for (const checkbox of nodes('[data-category-filter]')) checkbox.checked = categories.includes(checkbox.value);
  }

  setBuckets(values) {
    for (const checkbox of nodes('[data-bucket-filter]')) checkbox.checked = values.includes(checkbox.value);
  }

  resetFilters() {
    this.setCategories([]);
    this.setBuckets(defaultBuckets);
    node('[data-status-filter]').value = '';
    node('[data-show-unverified-toggle]').checked = false;
    this.showUnverified = false;
    this.expanded = new Set(['content']);
    this.viewers.forEach(viewer => viewer.setVisibility(false));
  }

  /** Единые параметры для списка и полного PDF-отчёта. */
  filters() {
    const query = differenceFilters(nodes('[data-category-filter]:checked').map(n => n.value), node('[data-status-filter]').value, this.showUnverified);
    query.set('view', 'review');
    const selected = nodes('[data-bucket-filter]:checked').map(n => n.value);
    (selected.length ? selected : ['none']).forEach(value => query.append('bucket', value));
    return query;
  }

  updateReport() {
    const report = node('[data-export-report]');
    if (this.job && this.ready) {
      report.href = jobUrl(this.job, `/report?${this.filters()}`);
      report.removeAttribute('aria-disabled');
    } else {
      report.removeAttribute('href');
      report.setAttribute('aria-disabled', 'true');
    }
  }

  updateMarked() {
    node('[data-marked-count]').textContent = this.marked.size;
    const button = node('[data-export-marked]');
    button.textContent = `Скачать отмеченные (${this.marked.size})`;
    button.disabled = !this.job || !this.ready || !this.marked.size || this.downloading;
  }

  clearMarks() {
    this.downloadController?.abort();
    this.downloadController = null;
    this.downloading = false;
    this.marked.clear();
    this.updateMarked();
    for (const input of nodes('[data-mark-difference]')) {
      input.checked = false;
      input.closest('li').classList.remove('differences__item--marked');
    }
  }

  /** Выбор хранится только в памяти вкладки; POST формирует отчёт, не меняя данные. */
  async downloadMarked() {
    if (!this.job || !this.ready || !this.marked.size || this.downloading) return;
    const job = this.job;
    const controller = new AbortController();
    this.downloadController = controller;
    this.downloading = true;
    this.updateMarked();
    try {
      const blob = await apiDownload(jobUrl(job, '/report/marked'), {
        method: 'POST', signal: controller.signal,
        headers: {'Content-Type':'application/json'},
        body: JSON.stringify([...this.marked]),
      });
      if (controller.signal.aborted || this.job !== job || !this.ready) return;
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement('a');
      anchor.href = url;
      anchor.download = 'comparison-marked.pdf';
      document.body.append(anchor);
      anchor.click();
      anchor.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (error) {
      if (!controller.signal.aborted) throw error;
    } finally {
      if (this.downloadController === controller) {
        this.downloadController = null;
        this.downloading = false;
        this.updateMarked();
      }
    }
  }

  /** Диагностика остаётся доступной, но не смешивается с подтверждёнными изменениями. */
  async setResult(job, summary, quiet = false, ready = true) {
    if (this.job !== job.id) this.clearMarks();
    this.job = job.id;
    this.ready = ready;
    this.checkError = job.error || (summary.ai_status === 'failed' ? 'Не удалось завершить ИИ-проверку.' : '');
    this.updateMarked();
    await this.load(false, quiet);
  }

  async setVisibility(value) {
    this.showUnverified = value;
    this.viewers.forEach(viewer => viewer.setVisibility(value));
    node('[data-bucket-filter][value="unverified"]').checked = value;
    if (value) this.expanded.add('unverified');
    if (!value && ['unverified','needs_review'].includes(node('[data-status-filter]').value)) node('[data-status-filter]').value = '';
    if (this.job) await this.load();
  }

  /** Запоздалые ответы не заменяют более свежий выбор или задание. */
  async load(append = false, quiet = false) {
    if (!this.job) return;
    const generation = ++this.generation;
    const job = this.job;
    const query = this.filters();
    this.updateReport();
    const offset = append ? this.items.length : 0;
    const selected = rowKey(this.items[this.index]);
    const list = node('[data-differences]');
    const scrollTop = list.scrollTop;
    const response = await apiRequest(jobUrl(job, `/differences?${query}&offset=${offset}&limit=200`));
    if (generation !== this.generation || this.job !== job) return;
    this.items = append ? [...this.items, ...response.items] : response.items;
    this.filtered = response.filtered_statistics;
    for (const [key, value] of Object.entries(response.statistics)) {
      const counter = node(`[data-stat="${key}"]`);
      if (counter) counter.textContent = value;
    }
    const {total, unverified: remaining} = response.statistics;
    node('[data-confirmed-summary]').textContent = `Найдено ${total} ${confirmationForms[plural.select(total)]}.`;
    const reviewNotice = remaining ? 'Некоторые фрагменты требуют визуальной проверки.' : '';
    const warning = [this.checkError, reviewNotice].filter(Boolean).join(' ');
    node('[data-warning]').hidden = !warning;
    node('[data-warning-text]').textContent = warning;
    node('[data-show-unverified]').hidden = !remaining;
    node('[data-filtered-count]').textContent = response.total;
    node('[data-list-count]').textContent = response.total;
    node('[data-load-more]').hidden = this.items.length >= response.total;
    this.renderList();
    if (quiet || append) list.scrollTop = scrollTop;
    const preserved = (quiet || append) ? this.items.findIndex(item => rowKey(item) === selected) : -1;
    const firstVisible = this.items.findIndex(item => item.important || this.expanded.has(item.bucket));
    if (preserved >= 0) await this.select(preserved, false);
    else if (firstVisible >= 0) await this.select(firstVisible);
    else this.clearDetails(this.items.length ? 'Раскройте нужный раздел различий' : 'По выбранным фильтрам различий нет');
  }

  renderList() {
    const list = node('[data-differences]');
    list.replaceChildren();
    this.items.forEach((item, index) => { if (item.important) list.append(this.makeRow(item, index)); });
    for (const bucket of buckets) {
      const count = (this.filtered[bucket] || 0) - this.items.filter(item => item.bucket === bucket && item.important).length;
      if (!count) continue;
      const group = document.createElement('li');
      group.className = 'review-group';
      const heading = document.createElement('button');
      heading.type = 'button';
      const open = this.expanded.has(bucket);
      heading.setAttribute('aria-expanded', String(open));
      heading.textContent = `${open ? '▾' : '▸'} ${labels[bucket]} (${count})`;
      heading.addEventListener('click', () => {
        if (this.expanded.has(bucket)) this.expanded.delete(bucket);
        else this.expanded.add(bucket);
        this.renderList();
      });
      group.append(heading);
      list.append(group);
      if (!open) continue;
      let loaded = 0;
      this.items.forEach((item, index) => {
        if (item.bucket !== bucket || item.important) return;
        loaded += 1;
        list.append(this.makeRow(item, index));
      });
      if (!loaded) {
        const more = document.createElement('li');
        more.className = 'differences__empty';
        more.textContent = 'Нажмите «Показать ещё» для загрузки следующих строк.';
        list.append(more);
      }
    }
    if (!this.items.length) {
      const empty = document.createElement('li');
      empty.className = 'differences__empty';
      empty.textContent = 'По выбранным фильтрам различий нет';
      list.append(empty);
    }
    this.updateMarked();
  }

  makeRow(item, index) {
    const li = document.createElement('li');
    li.className = 'differences__item';
    if (this.marked.has(rowKey(item))) li.classList.add('differences__item--marked');
    const mark = document.createElement('label');
    mark.className = 'review-mark';
    const checkbox = document.createElement('input');
    checkbox.type = 'checkbox';
    checkbox.dataset.markDifference = rowKey(item);
    checkbox.checked = this.marked.has(rowKey(item));
    checkbox.disabled = !this.ready || item.bucket === 'unverified';
    checkbox.setAttribute('aria-label', `Отметить: ${item.title}`);
    checkbox.addEventListener('change', () => {
      if (checkbox.checked) this.marked.add(rowKey(item));
      else this.marked.delete(rowKey(item));
      li.classList.toggle('differences__item--marked', checkbox.checked);
      this.updateMarked();
    });
    mark.append(checkbox);
    const button = document.createElement('button');
    button.className = 'differences__button';
    button.type = 'button';
    button.dataset.index = index;
    button.setAttribute('aria-current', String(index === this.index));
    const summary = document.createElement('span');
    summary.className = 'differences__summary';
    const title = document.createElement('strong');
    title.textContent = item.title;
    summary.append(title);
    if (item.display_note) {
      const note = document.createElement('span');
      note.className = 'review-diff-value';
      note.textContent = item.display_note;
      summary.append(note);
    }
    for (const [side, label] of item.display_note ? [] : [['old','Было'],['new','Стало']]) {
      const line = document.createElement('span');
      line.className = `review-diff-value review-diff-value--${side}`;
      const caption = document.createElement('b');
      caption.textContent = `${label}: `;
      line.append(caption, document.createTextNode(shortText(valueText(item, side))));
      summary.append(line);
    }
    const meta = document.createElement('small');
    meta.textContent = `Стр. ${pagesText(item, 'old')} / ${pagesText(item, 'new')}${item.member_ids.length > 1 ? ` · ${item.member_ids.length} фрагм.` : ''}`;
    summary.append(meta);
    button.append(summary);
    button.addEventListener('click', () => this.select(index));
    li.append(mark, button);
    return li;
  }

  /** Логическая строка использует реальный якорь; её атомы можно открыть отдельно. */
  async select(index, navigate = true) {
    if (index < 0 || index >= this.items.length) return;
    this.index = index;
    const item = this.items[index];
    const selection = navigate ? ++this.selection : this.selection;
    const job = this.job;
    this.renderDetails(item, index);
    for (const button of nodes('[data-index]')) button.setAttribute('aria-current', String(Number(button.dataset.index) === index));
    if (navigate) {
      try {
        await Promise.all([
          ...this.viewers.map(viewer => viewer.select(item)),
          this.onSelect(item, () => selection === this.selection && this.job === job && rowKey(this.items[this.index]) === rowKey(item)),
        ]);
      } catch (error) { this.onError(error); }
    }
  }

  renderDetails(item, index) {
    node('[data-detail-empty]').hidden = true;
    node('[data-detail-body]').hidden = false;
    node('[data-detail-title]').textContent = item.title;
    node('[data-detail-position]').textContent = `${index + 1}/${this.items.length}`;
    node('[data-detail-meta]').textContent = `Наша: ${pagesText(item, 'old')} · Контрагент: ${pagesText(item, 'new')}`;
    node('[data-detail-category]').textContent = item.bucket === 'signatures' ? 'Подписи и печати' : categoryLabel(item.category);
    node('[data-detail-reason]').textContent = (item.reason || '') + (item.unverified_reason ? ` · ${causes[item.unverified_reason] || item.unverified_reason}` : '');
    node('[data-detail-old]').textContent = valueText(item, 'old');
    node('[data-detail-new]').textContent = valueText(item, 'new');
    for (const side of ['old','new']) {
      const image = node(`[data-detail-${side}-image]`);
      image.hidden = !item.category.startsWith('graphic_') || !item[`${side}_regions`].length;
      if (!image.hidden) image.src = jobUrl(this.job, `/crop/${side}/${encodeURIComponent(item.id)}`);
      else image.removeAttribute('src');
    }
    node('[data-detail-source]').textContent = item.source === 'ai' ? `Источник: ИИ — ${item.verified_by === 'ai_visual' ? 'визуальная проверка' : item.status === 'confirmed' ? 'подтверждено' : 'требует проверки'}` : item.verified_by === 'ocr_recheck' ? 'Источник: алгоритмы; повторный OCR' : item.verified_by ? 'Источник: алгоритмы; перепроверено' : 'Источник: алгоритмическое сравнение';
    if (item.sources?.includes('ai') && item.source !== 'ai') node('[data-detail-source]').textContent += '; ИИ';
    node('[data-diff-prev]').disabled = index === 0;
    node('[data-diff-next]').disabled = index === this.items.length - 1;
    const memberList = node('[data-review-member-list]');
    memberList.replaceChildren();
    node('[data-review-members]').hidden = !(item.members?.length > 1);
    for (const member of item.members || []) {
      const button = document.createElement('button');
      button.className = 'button';
      button.type = 'button';
      button.textContent = `${categoryLabel(member.category)} · ${shortText(valueText(member, 'old'))} → ${shortText(valueText(member, 'new'))} · стр. ${pagesText(member, 'old')} / ${pagesText(member, 'new')}`;
      button.addEventListener('click', async () => {
        const job = this.job;
        const selection = ++this.selection;
        try {
          await Promise.all([
            ...this.viewers.map(viewer => viewer.select(member)),
            this.onSelect(member, () => selection === this.selection && this.job === job && rowKey(this.items[this.index]) === rowKey(item)),
          ]);
        } catch (error) { this.onError(error); }
      });
      memberList.append(button);
    }
  }

  clearDetails(message = 'Выберите изменение в списке') {
    this.index = -1;
    this.selection += 1;
    node('[data-detail-empty]').textContent = message;
    node('[data-detail-empty]').hidden = false;
    node('[data-detail-body]').hidden = true;
    node('[data-detail-position]').textContent = '—';
    node('[data-diff-prev]').disabled = true;
    node('[data-diff-next]').disabled = true;
    for (const side of ['old','new']) node(`[data-detail-${side}-image]`).removeAttribute('src');
    node('[data-review-member-list]').replaceChildren();
  }

  clear() {
    this.generation += 1;
    this.selection += 1;
    this.job = null;
    this.ready = false;
    this.items = [];
    this.filtered = {};
    this.clearMarks();
    this.resetFilters();
    node('[data-differences]').replaceChildren();
    node('[data-list-count]').textContent = '0';
    node('[data-filtered-count]').textContent = '—';
    node('[data-load-more]').hidden = true;
    node('[data-warning]').hidden = true;
    node('[data-warning]').open = false;
    node('[data-confirmed-summary]').hidden = true;
    node('[data-confirmed-summary]').textContent = '';
    for (const counter of nodes('[data-stat]')) counter.textContent = '—';
    this.updateReport();
    this.clearDetails('Различия появятся после анализа документов');
  }
}
