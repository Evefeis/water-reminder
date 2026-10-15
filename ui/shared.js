/* 喝水提醒 · 前端公共逻辑 */
const invoke = (window.__TAURI__ && window.__TAURI__.core && window.__TAURI__.core.invoke)
  ? window.__TAURI__.core.invoke
  : async (cmd, args) => { console.warn('Tauri core.invoke unavailable:', cmd, args); return null; };

const listen = (window.__TAURI__ && window.__TAURI__.event && window.__TAURI__.event.listen)
  ? window.__TAURI__.event.listen
  : async (ev, cb) => { console.warn('Tauri event.listen unavailable:', ev); return () => {}; };


let _state = null;
const _stateListeners = [];

async function refreshState() {
  try {
    _state = await invoke('cmd_get_state');
    _stateListeners.forEach(fn => { try { fn(_state); } catch (e) {} });
  } catch (e) { console.error(e); }
  return _state;
}
function onState(fn) { _stateListeners.push(fn); if (_state) fn(_state); }
function state() { return _state; }

async function initState(onChange) {
  if (onChange) onState(onChange);
  await listen('state-changed', () => refreshState().then(s => {
    // onState listeners already fired inside refreshState
  }));
  return refreshState();
}

function pctColor(pct) {
  if (pct >= 100) return '#3FB950';
  if (pct >= 75) return '#58A6FF';
  if (pct >= 50) return '#F0883E';
  if (pct >= 25) return '#F85149';
  return '#8B949E';
}

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

function hmNow() {
  const d = new Date();
  return String(d.getHours()).padStart(2, '0') + ':' + String(d.getMinutes()).padStart(2, '0');
}
