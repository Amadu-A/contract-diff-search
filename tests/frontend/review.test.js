// tests/frontend/review.test.js
/** Отмена устаревшего скачивания и общий безопасный транспорт отчётов. */
import test from 'node:test';
import assert from 'node:assert/strict';
import { apiDownload } from '../../app/web/static/js/api.js';
import { Results } from '../../app/web/static/js/features/results.js';
import { visibleDifference, isUnverified } from '../../app/web/static/js/state.js';

test('важная рукописная оговорка видна при скрытом OCR-шуме и сохраняет статус', () => {
  const warning = {active:true, status:'unverified', category:'unverified_region', subcategories:['handwritten_content']};
  assert.equal(visibleDifference(warning, false), true);
  assert.equal(isUnverified(warning), true);
  assert.equal(visibleDifference({...warning, subcategories:[]}, false), false);
  assert.equal(visibleDifference({...warning, active:false}, false), false);
});

test('PDF использует общие cookie и CSRF, сохраняя тело POST', async () => {
  let sent;
  const original = globalThis.fetch;
  globalThis.fetch = async (path, options) => {
    sent = {path, ...options};
    return new Response('pdf', {headers: {'Content-Type':'application/pdf'}});
  };
  try {
    const blob = await apiDownload('/report', {method:'POST', body:'["r-id"]'});
    assert.equal(await blob.text(), 'pdf');
    assert.equal(sent.credentials, 'same-origin');
    assert.equal(sent.headers['X-Requested-With'], 'ContractDiff');
    assert.equal(sent.body, '["r-id"]');
  } finally { globalThis.fetch = original; }
});

test('ошибка и неверный формат не скачиваются под видом PDF', async () => {
  const original = globalThis.fetch;
  try {
    globalThis.fetch = async () => new Response('{"detail":"Обновите список"}', {status:409});
    await assert.rejects(apiDownload('/report'), /Обновите список/);
    globalThis.fetch = async () => new Response('<html>error</html>', {headers:{'Content-Type':'text/html'}});
    await assert.rejects(apiDownload('/report'), /не вернул PDF/);
  } finally { globalThis.fetch = original; }
});

test('сброс отметок отменяет скачивание даже при повторе того же задания', async () => {
  const originalFetch = globalThis.fetch;
  const originalDocument = globalThis.document;
  const control = {textContent:'', disabled:false};
  let signal;
  globalThis.document = {querySelector: () => control, querySelectorAll: () => []};
  globalThis.fetch = async (_, options) => new Promise((resolve, reject) => {
    signal = options.signal;
    signal.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')));
  });
  try {
    const results = Object.assign(Object.create(Results.prototype), {
      job:'same-job', ready:true, marked:new Set(['r-id']), downloading:false,
    });
    const pending = results.downloadMarked();
    results.clearMarks();
    await pending;
    assert.equal(signal.aborted, true);
    assert.equal(results.marked.size, 0);
    assert.equal(results.downloading, false);
    assert.equal(control.disabled, true);
  } finally {
    globalThis.fetch = originalFetch;
    globalThis.document = originalDocument;
  }
});
