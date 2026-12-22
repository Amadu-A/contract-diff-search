// app/web/static/js/app.js
/** Сборка frontend-модулей и жизненный цикл одного временного сравнения. */
import { apiRequest, jobUrl } from './api.js';
import { terminalStatus } from './state.js';
import { UploadCard } from './features/upload.js';
import { Viewer } from './features/viewer.js';
import { Results } from './features/results.js';
import { AIProgress } from './features/ai-progress.js';

const form = document.querySelector('[data-comparison-form]');
const readOnly = window.location.pathname === '/open';
let accessTicket = readOnly ? new URLSearchParams(window.location.hash.slice(1)).get('ticket') : null;
if (readOnly && window.location.hash) history.replaceState(null, '', window.location.pathname + window.location.search);
const start = document.querySelector('[data-start]');
const cancel = document.querySelector('[data-cancel]');
const progress = document.querySelector('[data-progress]');
const stage = document.querySelector('[data-stage]');
const confirmedSummary = document.querySelector('[data-confirmed-summary]');
const reportDownload = document.querySelector('[data-export-report]');

/** Убирает ссылку на прежний отчёт при новом запуске, сбросе и истечении TTL. */
function clearReport() {
  reportDownload.removeAttribute('href');
  reportDownload.setAttribute('aria-disabled', 'true');
}
let currentJob = null;
let generation = 0;
let pollTimer;
let expires = 0;
let busy = false;
let sync = true;
let toastTimer;
let displayedJob = null;
let lastAIRevision = '';
let books;
let fileRevision = 0;
let excel = false;

/** Переключает существующую страницу, сохраняя настройки ИИ для документов. */
async function bookMode(active, files = null) {
  const revision = ++fileRevision;
  books?.clear();
  excel = active;
  document.body.classList.toggle('excel', active);
  document.body.classList.toggle('initial', !active && !readOnly && cards.every(card => !card.file));
  document.querySelector('[data-books]').hidden = !active;
  document.querySelector('.ai-modes').hidden = readOnly || active;
  if (!active) return;
  const { Workbooks } = await import('./features/books.js');
  if (revision !== fileRevision) return;
  books ??= new Workbooks(showError);
  if (files) books.load(files);
}

/** Показывает понятную ошибку и не раскрывает технических ответов сервера. */
function showError(error) {
  const toast = document.querySelector('[data-toast]');
  toast.textContent = error.message || String(error);
  toast.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { toast.hidden = true; }, 9000);
}

/** Записывает только реальные события текущего задания в панель уведомлений. */
function event(message) {
  const list = document.querySelector('[data-events]');
  if (!list.dataset.started) { list.replaceChildren(); list.dataset.started = 'true'; }
  const item = document.createElement('li');
  item.textContent = `${new Date().toLocaleTimeString('ru-RU')} · ${message}`;
  list.prepend(item);
  while (list.childElementCount > 50) list.lastElementChild.remove();
  document.querySelector('[data-notification-dot]').hidden = false;
}

/** Синхронизирует ручной переход только по подтверждённому соответствию страниц. */
async function synchronize(side, page) {
  if (!sync || !currentJob) return;
  try {
    const job = currentJob.id;
    const own = viewers.find(viewer => viewer.side === side);
    const sequence = own.sequence;
    const mapping = await apiRequest(jobUrl(job, `/correspondence/${side}/${page}`));
    if (!sync || currentJob?.id !== job || own.sequence !== sequence) return;
    if (mapping.page) await viewers.find(viewer => viewer.side !== side).go(mapping.page);
    else showError(new Error('Соответствие страницы не установлено. Выберите страницу второй редакции вручную.'));
  } catch (error) { showError(error); }
}

const viewers = [...document.querySelectorAll('[data-viewer]')].map(root => new Viewer(root, synchronize, showError));
const results = new Results(viewers, showError, async (item, current) => {
  if (!sync || !currentJob || !current()) return;
  const job = currentJob.id;
  const side = item.old_regions.length ? 'old' : item.new_regions.length ? 'new' : null;
  if (!side) return;
  const other = side === 'old' ? 'new' : 'old';
  if (item[`${other}_regions`].length) return;
  const sequences = viewers.map(viewer => viewer.sequence);
  // Запрос начинается параллельно с загрузкой страниц и не зависит от img.decode().
  const mapping = await apiRequest(jobUrl(job, `/correspondence/${side}/${item[`${side}_regions`][0].page}?difference_id=${encodeURIComponent(item.id)}`));
  if (!sync || currentJob?.id !== job || !current() || viewers.some((viewer, index) => viewer.sequence !== sequences[index])) return;
  if (mapping.page) await viewers.find(viewer => viewer.side === other).go(mapping.page);
  else showError(new Error('Не удалось установить соответствующую страницу второй редакции. Выберите её вручную.'));
});
const aiProgress = new AIProgress(showError, retryAI, readOnly);
document.querySelector('[data-show-unverified-toggle]').addEventListener('change', event => results.setVisibility(event.target.checked).catch(showError));

/** Загружает checkpoint, сохраняя выбор и прокрутку при поступлении результатов ИИ. */
async function displayResult(job, run, quiet = false) {
  const summary = await apiRequest(jobUrl(job.id, '/result'));
  if (run !== generation) return;
  if (summary.comparison_type === 'spreadsheet') {
    await bookMode(true);
    if (run !== generation) return;
    await books.result(job.id,summary);
    if(run!==generation) return;
    displayedJob = job.id;
    return summary;
  }
  if (displayedJob !== job.id) {
    await Promise.all(viewers.map(viewer => viewer.setDocument(job.id, summary.documents[viewer.side], summary.exports[viewer.side])));
    if (run !== generation) return;
    displayedJob = job.id;
  } else {
    viewers.forEach(viewer => { viewer.exports = summary.exports[viewer.side]; viewer.updateExports(); });
    await Promise.all(viewers.map(viewer => viewer.refreshRegions()));
    if (run !== generation) return;
  }
  await results.setResult(job, summary, quiet, terminalStatus(job.status));
  if (run !== generation) return;
  results.updateReport();
  aiProgress.update(job, summary.ai_progress, summary.verification_metrics);
  // Для обычного запуска полный режим не показывается даже в диагностике.
  document.querySelector('[data-ai-mode-full]').hidden = !job.ai_full;
  document.querySelector('[data-delete]').hidden = readOnly;
  return summary;
}

/** Повторяет сохранённые незавершённые операции, сохраняя уже извлечённые документы. */
async function retryAI() {
  if (readOnly || !currentJob || busy) return;
  const run = ++generation;
  results.ready = false;
  results.clearMarks();
  results.updateReport();
  results.renderList();
  setBusy(true);
  try {
    currentJob = await apiRequest(jobUrl(currentJob.id, '/ai/retry'), {method:'POST'});
  } catch (error) {
    results.ready = terminalStatus(currentJob.status);
    results.updateReport();
    results.updateMarked();
    results.renderList();
    setBusy(false);
    throw error;
  }
  progress.hidden = false;
  progress.classList.remove('progress--done');
  confirmedSummary.hidden = true;
  poll(currentJob.id, run);
}

/** Пересчитывает допустимость запуска после проверки карточек. */
function updateFiles() {
  const formats = cards.map(card => card.root.dataset.format);
  const mixed = formats.includes('xlsx') && formats.some(f => f && f !== 'xlsx');
  start.disabled = busy || mixed || cards.some(card => !card.file) || (excel && !!displayedJob);
  if (mixed && !busy) {
    stage.textContent = 'Для сравнения Excel выберите два файла XLSX';
    progress.hidden = false;
  }
}
function filesChanged() {
  generation++;
  expires = 0;
  displayedJob = null;
  progress.hidden = true;
  results.clear();
  clearReport();
  aiProgress.clear();
  viewers.forEach(viewer => viewer.clear());
  const files = cards.map(card => card.root.dataset.format === 'xlsx' ? card.file : null);
  bookMode(files.some(Boolean),files).catch(showError);
  updateFiles();
}
const cards = [...document.querySelectorAll('[data-upload]')].map(root => new UploadCard(root, Number(form.dataset.maxFileMb), filesChanged));

/** Блокирует конфликтующие действия, оставляя доступной отмену и сброс. */
function setBusy(value) {
  busy = value;
  cards.forEach(card => card.setBusy(value));
  for (const control of document.querySelectorAll('[data-ai-unverified]')) control.disabled = value;
  start.hidden = readOnly || value;
  cancel.hidden = readOnly || !value;
  updateFiles();
}

/** Опрашивает сохранённый статус, останавливаясь на любом конечном состоянии. */
async function poll(id, run) {
  try {
    const job = await apiRequest(jobUrl(id));
    if (run !== generation) return;
    if (currentJob?.stage !== job.stage) event(job.stage);
    currentJob = job;
    if (!excel && job.comparison_type !== 'spreadsheet') aiProgress.update(job);
    document.querySelector('[data-ai-mode-full]').hidden = !job.ai_full;
    expires = job.expires;
    if (!terminalStatus(job.status)) {
      stage.textContent = job.stage;
      const revision = JSON.stringify(job.ai_progress || {});
      if (Object.keys(job.ai_progress || {}).length && revision !== lastAIRevision) {
        await displayResult(job, run, true);
        if (run !== generation) return;
        lastAIRevision = revision;
      }
      pollTimer = setTimeout(() => poll(id, run), 1200);
      return;
    }
    const completed = ['completed','completed_with_warnings'].includes(job.status);
    if (completed || (displayedJob === id && ['cancelled','failed'].includes(job.status))) {
      const summary = await displayResult(job, run, displayedJob === id);
      if (run !== generation || !summary) return;
      setBusy(false);
      progress.classList.add('progress--done');
      if (completed) stage.textContent = 'Сравнение завершено.';
      else if (job.status === 'cancelled') stage.textContent = 'Проверка отменена; сохранён частичный результат';
      else stage.textContent = job.error || 'Ошибка обработки документов';
      confirmedSummary.hidden = !completed || excel;
      if (excel) { progress.hidden = true; updateFiles(); }
      document.querySelector('[data-delete]').hidden = readOnly;
      event('Результат и доступные экспорты готовы');
    } else {
      setBusy(false);
      stage.textContent = job.error || (job.status === 'cancelled' ? 'Сравнение отменено' : 'Задание недоступно');
      if (job.error) showError(new Error(job.error));
      event(job.error || job.status);
    }
  } catch (error) {
    if (run !== generation) return;
    setBusy(false);
    showError(error);
    stage.textContent = 'Не удалось получить состояние задания';
  }
}

/** Отправляет выбранные файлы и запускает polling; никаких фиктивных процентов нет. */
form.addEventListener('submit', async submitEvent => {
  submitEvent.preventDefault();
  if (readOnly || busy || start.disabled || cards.some(card => !card.file)) return;
  const run = ++generation;
  clearTimeout(pollTimer);
  results.clear();
  clearReport();
  aiProgress.clear();
  displayedJob = null;
  lastAIRevision = '';
  viewers.forEach(viewer => viewer.clear());
  setBusy(true);
  progress.hidden = false;
  progress.classList.remove('progress--done');
  stage.textContent = 'Передача и проверка файлов';
  try {
    if (currentJob) await apiRequest(jobUrl(currentJob.id), {method:'DELETE'}).catch(() => {});
    const body = new FormData();
    cards.forEach(card => body.append(card.root.dataset.upload, card.file));
    // Веб-интерфейс использует только адресную проверку. Контракт API сохранён.
    body.append('ai_full', 'false');
    body.append('ai_unverified', String(!excel && document.querySelector('[data-ai-unverified]').checked));
    const job = await apiRequest('/api/v1/comparisons', {method:'POST', body});
    if (run !== generation) {
      await apiRequest(jobUrl(job.id), {method:'DELETE'});
      return;
    }
    currentJob = job;
    event('Документы приняты, задание поставлено в очередь');
    poll(job.id, run);
  } catch (error) {
    if (run !== generation) return;
    setBusy(false);
    showError(error);
    stage.textContent = 'Файлы не приняты';
  }
});

/** Сбрасывает данные и прекращает доступ к предыдущему результату на сервере. */
async function reset() {
  if (readOnly) return;
  ++generation;
  clearTimeout(pollTimer);
  const previous = currentJob;
  currentJob = null;
  expires = 0;
  results.clear();
  clearReport();
  aiProgress.clear();
  displayedJob = null;
  lastAIRevision = '';
  viewers.forEach(viewer => viewer.clear());
  cards.forEach(card => card.setFile(null, false));
  if (!excel) document.querySelector('[data-ai-unverified]').checked = true;
  bookMode(false);
  document.querySelector('[data-delete]').hidden = true;
  progress.hidden = true;
  setBusy(false);
  if (previous) {
    await apiRequest(jobUrl(previous.id), {method:'DELETE'}).catch(showError);
    event('Результат удалён, доступ закрыт');
  }
}

document.querySelector('[data-reset]').addEventListener('click', reset);
document.querySelector('[data-delete]').addEventListener('click', reset);
cancel.addEventListener('click', async () => {
  if (!currentJob) return;
  try { await apiRequest(jobUrl(currentJob.id, '/cancel'), {method:'POST'}); event('Отмена запрошена'); }
  catch (error) { showError(error); }
});
document.querySelector('[data-sync]').addEventListener('click', event => {
  sync = !sync;
  event.currentTarget.setAttribute('aria-pressed', String(sync));
  event.currentTarget.title = sync ? 'Связанные переходы включены' : 'Связанные переходы выключены';
});
document.querySelector('[data-help]').addEventListener('click', () => document.querySelector('[data-help-dialog]').showModal());
document.querySelector('[data-notifications]').addEventListener('click', () => {
  document.querySelector('[data-events-dialog]').showModal();
  document.querySelector('[data-notification-dot]').hidden = true;
});
setInterval(() => {
  if (!expires || !currentJob || busy) return;
  const seconds = Math.max(0, Math.ceil(expires - Date.now() / 1000));
  document.querySelector('[data-retention]').textContent = `◷ Файлы будут удалены через ${Math.ceil(seconds / 60)} мин.`;
  if (!seconds) {
    ++generation;
    clearTimeout(pollTimer);
    viewers.forEach(viewer => viewer.clear());
    results.clear();
    clearReport();
    aiProgress.clear();
    displayedJob = null;
    if (excel) {
      cards.forEach(card => card.setFile(null,false));
      bookMode(false);
    }
    setBusy(false);
    currentJob = null;
    document.querySelector('[data-delete]').hidden = true;
    document.querySelector('[data-retention]').textContent = readOnly ? 'Срок хранения истёк. Результат недоступен.' : 'Срок хранения истёк. Загрузите документы повторно.';
  }
}, 1000);

/** Открывает готовое задание по одноразовому билету; OCR и обработка не запускаются. */
async function openResult() {
  document.body.classList.remove('initial');
  form.querySelector('.comparison-form__uploads').hidden = true;
  document.querySelector('.ai-modes').hidden = true;
  document.querySelector('[data-reset]').hidden = true;
  document.querySelector('[data-read-only-note]').hidden = false;
  setBusy(false);
  progress.hidden = false;
  try {
    let id = new URLSearchParams(window.location.search).get('job');
    if (accessTicket) {
      const access = await apiRequest('/api/v1/result-access', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({ticket:accessTicket})});
      id = access.job_id;
      history.replaceState(null, '', `/open?job=${encodeURIComponent(id)}`);
    }
    if (!id || !/^[0-9a-f-]{36}$/.test(id)) throw new Error('Ссылка недействительна или уже использована');
    await poll(id, ++generation);
  } catch (error) {
    showError(error);
    stage.textContent = 'Результат по ссылке недоступен';
  } finally {
    accessTicket = null;
  }
}
if (readOnly) openResult();
