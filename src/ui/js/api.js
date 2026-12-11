/**
 * Слой 0 (Infrastructure): единый мост к window.pywebview.api.
 *
 * Все вызовы Python API во фронтенде идут через api() / callApi().
 * Единый контракт бэкенда: каждый публичный метод LauncherApi возвращает
 * объект `{ ok: boolean, error?: string, ... }`.
 */

function api() {
  return window.pywebview && window.pywebview.api ? window.pywebview.api : null;
}

function isApiReady() {
  return Boolean(api());
}

function hasApiMethod(method) {
  const bridge = api();
  return Boolean(bridge && typeof bridge[method] === "function");
}

function uiLog(msg) {
  try {
    const bridge = api();
    if (bridge && typeof bridge.log_ui_event === "function") {
      bridge.log_ui_event(String(msg));
    }
  } catch (_) {
    // Логгер не должен ронять UI
  }
}

/**
 * Унифицированный вызов метода LauncherApi с проверкой контракта `{ ok: bool }`.
 *
 * @param {string} method Имя публичного метода LauncherApi.
 * @param {Array} args Аргументы вызова.
 * @param {Object} [opts]
 * @param {(msg: string) => void} [opts.onError] Колбэк отображения ошибки (например, showToast).
 * @param {string} [opts.fallbackError] Сообщение по умолчанию, если `res.error` пуст.
 * @param {boolean} [opts.silent=false] Не вызывать `onError` при ошибке.
 * @returns {Promise<Object>} Всегда возвращает объект с полем `ok: boolean`.
 */
async function callApi(method, args = [], opts = {}) {
  const { onError = null, fallbackError = "Ошибка выполнения операции", silent = false } = opts;
  const bridge = api();
  if (!bridge || typeof bridge[method] !== "function") {
    const err = `API-метод ${method} недоступен`;
    if (!silent && typeof onError === "function") onError(err);
    return { ok: false, error: err };
  }
  try {
    const res = await bridge[method](...args);
    if (!res || res.ok === false) {
      const msg = (res && res.error) ? String(res.error) : fallbackError;
      if (!silent && typeof onError === "function") onError(msg);
      return res && typeof res === "object" ? res : { ok: false, error: msg };
    }
    return res;
  } catch (err) {
    const msg = (err && err.message) ? String(err.message) : fallbackError;
    uiLog(`API ERROR [${method}]: ${msg}`);
    if (!silent && typeof onError === "function") onError(msg);
    return { ok: false, error: msg };
  }
}

export {
  api,
  callApi,
  hasApiMethod,
  isApiReady,
  uiLog,
};
