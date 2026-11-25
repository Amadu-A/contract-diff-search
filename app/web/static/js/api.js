// app/web/static/js/api.js
/** Единая работа с API, безопасными ошибками, cookie и CSRF-заголовком. */
async function apiResponse(path, options = {}) {
  const response = await fetch(path, {
    ...options,
    credentials: 'same-origin',
    headers: { 'X-Requested-With': 'ContractDiff', ...options.headers },
  });
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    throw new Error(typeof body.detail === 'string' ? body.detail : `Ошибка запроса (${response.status})`);
  }
  return response;
}

/** Получает JSON через общие правила доступа и обработки ошибок. */
export async function apiRequest(path, options = {}) {
  const response = await apiResponse(path, options);
  return response.status === 204 ? null : response.json();
}

/** Скачивает PDF с теми же cookie, CSRF-заголовком и отменой устаревшего запроса. */
export async function apiDownload(path, options = {}) {
  const response = await apiResponse(path, options);
  if (!response.headers.get('Content-Type')?.startsWith('application/pdf')) {
    throw new Error('Сервер не вернул PDF-отчёт');
  }
  return response.blob();
}

/** Строит только относительные адреса текущего задания без секретов в URL. */
export function jobUrl(id, suffix = '') {
  return `/api/v1/comparisons/${encodeURIComponent(id)}${suffix}`;
}
