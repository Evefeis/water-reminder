/* 今日曲线：午休底纹 + 目标线 + 基准线 + 累计曲线 + 数据点，可翻 7 天 */
const { getCurrentWindow } = window.__TAURI__.window;
const win = getCurrentWindow();
const canvas = document.getElementById('chart');
const ctx = canvas.getContext('2d');
const tip = document.getElementById('tip');

const BG = '#0D1117', FG = '#E6EDF3', MUTED = '#8B949E', ACCENT = '#58A6FF',
      OK = '#3FB950', WARN = '#F0883E', GRID = '#21262D', FILL = '#1F3A5F', CARD = '#161B22';

let settings = null;
let history = [];       // 最近 8 天（含今天）
let dayOffset = 0;      // 0 = 今天，1 = 昨天…
let points = [];        // hover 数据点

function parseHM(s) {
  const m = /^(\d{1,2}):(\d{2})$/.exec((s || '').trim());
  return m ? [+m[1], +m[2]] : null;
}

async function load() {
  settings = await invoke('cmd_get_settings');
  history = await invoke('cmd_get_history', { days: 8 });
  const today = await invoke('cmd_get_today');
  history = history.filter(h => h.date !== today.date);
  history.push(today);
  history.sort((a, b) => a.date < b.date ? -1 : 1);
  draw();
}

function curDay() {
  const i = Math.max(0, history.length - 1 - dayOffset);
  return history[i];
}
function isToday() { return dayOffset === 0; }

function draw() {
  const dpr = window.devicePixelRatio || 1;
  const W = canvas.clientWidth, H = canvas.clientHeight;
  canvas.width = W * dpr; canvas.height = H * dpr;
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, W, H);

  const d = curDay();
  if (!d) return;
  const ws = parseHM(settings.work_start) || [9, 0];
  const we = parseHM(settings.work_end) || [18, 30];
  const ls = parseHM(settings.lunch_start) || [12, 0];
  const le = parseHM(settings.lunch_end) || [13, 30];
  const t0 = ws[0] * 60 + ws[1], t1 = we[0] * 60 + we[1];
  const total = d.total || settings.goal_ml;
  const logs = d.logs || [];

  const padL = 44, padR = 12, padT = 12, padB = 26;
  const x0 = padL, x1 = W - padR, y0 = padT, y1 = H - padB;
  const X = mm => x0 + (mm - t0) / (t1 - t0) * (x1 - x0);
  const vmax = Math.max(total, d.drunk) * 1.08;
  const Y = v => y1 - v / vmax * (y1 - y0);

  // 午休底纹
  const lx0 = X(ls[0] * 60 + ls[1]), lx1 = X(le[0] * 60 + le[1]);
  if (lx1 > lx0) {
    ctx.fillStyle = CARD;
    ctx.fillRect(lx0, y0, lx1 - lx0, y1 - y0);
    ctx.fillStyle = MUTED; ctx.font = '11px sans-serif'; ctx.textAlign = 'center';
    ctx.fillText('午休', (lx0 + lx1) / 2, y0 + 12);
  }

  // 横向网格（每 3 小时）
  ctx.strokeStyle = GRID; ctx.lineWidth = 1;
  ctx.fillStyle = MUTED; ctx.font = '11px sans-serif'; ctx.textAlign = 'center';
  for (let t = Math.ceil(t0 / 180) * 180; t <= t1; t += 180) {
    const x = X(t);
    ctx.beginPath(); ctx.moveTo(x, y0); ctx.lineTo(x, y1); ctx.stroke();
    ctx.fillText(`${Math.floor(t / 60)}:${String(t % 60).padStart(2, '0')}`, x, y1 + 16);
  }
  // 纵向网格（0 / 一半 / 目标）
  ctx.textAlign = 'right';
  for (const f of [0, 0.5, 1]) {
    const v = total * f, y = Y(v);
    ctx.beginPath(); ctx.moveTo(x0, y); ctx.lineTo(x1, y); ctx.stroke();
    ctx.fillText(String(Math.round(v)), x0 - 6, y + 4);
  }

  // 目标线
  ctx.strokeStyle = OK; ctx.setLineDash([5, 3]);
  ctx.beginPath(); ctx.moveTo(x0, Y(total)); ctx.lineTo(x1, Y(total)); ctx.stroke();
  ctx.setLineDash([]);

  // 进度基准线（扣午休，午休段断开）
  const effTotal = Math.max(1, (t1 - t0) - ((le[0] * 60 + le[1]) - (ls[0] * 60 + ls[1])));
  const basePts = [];
  for (let mm = t0; mm <= t1; mm += 10) {
    let el = mm - t0;
    const lsm = ls[0] * 60 + ls[1], lem = le[0] * 60 + le[1];
    el -= Math.max(0, Math.min(mm, lem) - lsm);
    basePts.push([mm, Math.min(total, el / effTotal * total)]);
  }
  ctx.strokeStyle = MUTED; ctx.setLineDash([2, 3]);
  let seg = [];
  const flush = () => {
    if (seg.length >= 2) {
      ctx.beginPath();
      seg.forEach(([mm, v], i) => i ? ctx.lineTo(X(mm), Y(v)) : ctx.moveTo(X(mm), Y(v)));
      ctx.stroke();
    }
    seg = [];
  };
  for (const [mm, v] of basePts) {
    if (ls[0] * 60 + ls[1] <= mm && mm < le[0] * 60 + le[1]) flush();
    else seg.push([mm, v]);
  }
  flush();
  ctx.setLineDash([]);

  // 累计曲线
  const pts = [[t0, 0]];
  let acc = 0;
  for (const lg of logs) {
    const m = /^(\d{1,2}):(\d{2})$/.exec(lg.time || '');
    if (!m) continue;
    acc += lg.amount || 0;
    pts.push([Math.min(+m[1] * 60 + +m[2], t1), acc]);
  }
  if (isToday()) {
    const now = new Date();
    const nm = Math.min(now.getHours() * 60 + now.getMinutes(), t1);
    if (nm >= pts[pts.length - 1][0]) pts.push([nm, acc]);
  }
  if (pts.length >= 2) {
    // 填充
    ctx.beginPath();
    pts.forEach(([mm, v], i) => i ? ctx.lineTo(X(mm), Y(v)) : ctx.moveTo(X(mm), Y(v)));
    ctx.lineTo(X(pts[pts.length - 1][0]), y1);
    ctx.lineTo(X(pts[0][0]), y1);
    ctx.closePath();
    ctx.fillStyle = FILL; ctx.fill();
    // 曲线
    ctx.beginPath();
    pts.forEach(([mm, v], i) => i ? ctx.lineTo(X(mm), Y(v)) : ctx.moveTo(X(mm), Y(v)));
    ctx.strokeStyle = ACCENT; ctx.lineWidth = 2.5; ctx.lineJoin = 'round'; ctx.lineCap = 'round';
    ctx.stroke();
  }

  // 数据点
  points = [];
  acc = 0;
  for (const lg of logs) {
    const m = /^(\d{1,2}):(\d{2})$/.exec(lg.time || '');
    if (!m) continue;
    const amt = lg.amount || 0;
    acc += amt;
    const px = X(Math.min(+m[1] * 60 + +m[2], t1)), py = Y(acc);
    const r = amt < 100 ? 4 : 5;
    ctx.beginPath(); ctx.arc(px, py, r, 0, 7);
    ctx.fillStyle = BG; ctx.fill();
    ctx.strokeStyle = ACCENT; ctx.lineWidth = 2; ctx.stroke();
    const raw = lg.raw || amt;
    const kind = { tea: '茶', coffee: '咖啡', milk: '牛奶' }[lg.kind] || '';
    points.push({ px, py, label: `${lg.time}  +${raw} ml${kind ? ' ' + kind : ''}（累计 ${acc} ml）` });
  }

  // 头部
  const pct = total ? Math.min(100, Math.round(d.drunk / total * 100)) : 0;
  document.getElementById('big-num').textContent = d.drunk;
  document.getElementById('big-unit').textContent = `/ ${total} ml`;
  const pctEl = document.getElementById('pct');
  pctEl.textContent = pct + '%';
  pctEl.style.color = pct >= 100 ? OK : ACCENT;
  document.getElementById('log-count').textContent = `${logs.length} 笔记录`;
  const dateLabel = isToday() ? '今天' : d.date.slice(5).replace('-', '月') + '日';
  document.getElementById('day-title').textContent =
    `${dateLabel}${d.drunk >= total ? ' · 已达标' : ''}${d.day_off ? ' · 休息' : ''}`;
  document.getElementById('prev-day').disabled = dayOffset >= history.length - 1;
  document.getElementById('next-day').disabled = dayOffset <= 0;

  // 此刻状态（只对今天有意义）
  const statusEl = document.getElementById('status-line');
  if (isToday()) {
    const now = new Date();
    const nm = now.getHours() * 60 + now.getMinutes();
    let el = nm - t0;
    el -= Math.max(0, Math.min(nm, le[0] * 60 + le[1]) - (ls[0] * 60 + ls[1]));
    const expected = Math.min(total, Math.max(0, el) / effTotal * total);
    const dev = d.drunk - expected;
    if (dev >= 30) { statusEl.textContent = `此刻该喝 ${Math.round(expected)} ml · 超前 ${Math.round(dev)} ml`; statusEl.style.color = OK; }
    else if (dev <= -30) { statusEl.textContent = `此刻该喝 ${Math.round(expected)} ml · 落后 ${Math.round(-dev)} ml`; statusEl.style.color = WARN; }
    else { statusEl.textContent = `此刻该喝 ${Math.round(expected)} ml · 进度正常`; statusEl.style.color = MUTED; }
  } else {
    statusEl.textContent = d.date;
    statusEl.style.color = MUTED;
  }

  // 头像
  const st = window.__chartState;
  if (st) {
    const key = st.is_lunch && isToday() ? 'sleep' : st.stage;
    document.getElementById('avatar').src =
      `assets/tom/${key === 'sleep' ? 'sleep' : { s1: 'stage1_thirsty', s2: 'stage2_want', s3: 'stage3_half', s4: 'stage4_bliss' }[key]}.png`;
  }
}

// hover 提示
canvas.addEventListener('mousemove', e => {
  const r = canvas.getBoundingClientRect();
  const mx = e.clientX - r.left, my = e.clientY - r.top;
  let best = null, bd = 14;
  for (const p of points) {
    const dd = Math.hypot(p.px - mx, p.py - my);
    if (dd < bd) { bd = dd; best = p; }
  }
  if (best) {
    tip.style.display = 'block';
    tip.textContent = best.label;
    tip.style.left = Math.min(best.px + 12, r.width - tip.offsetWidth - 4) + 'px';
    tip.style.top = (best.py - 34) + 'px';
  } else {
    tip.style.display = 'none';
  }
});
canvas.addEventListener('mouseleave', () => tip.style.display = 'none');

document.getElementById('prev-day').onclick = () => { dayOffset++; draw(); };
document.getElementById('next-day').onclick = () => { dayOffset--; draw(); };
document.getElementById('btn-refresh').onclick = load;
document.getElementById('btn-close').onclick = () => {
  if (win && win.hide) win.hide().catch(() => invoke('cmd_hide_window', { label: 'chart' }));
  else invoke('cmd_hide_window', { label: 'chart' });
};
document.querySelectorAll('[data-add]').forEach(b => {
  b.onclick = async () => {
    try {
      await invoke('cmd_record', { amount: +b.dataset.add, kind: 'water' });
      load();
    } catch (e) {
      console.error(e);
    }
  };
});

window.addEventListener('resize', () => { if (settings) draw(); });

(async () => {
  try {
    await listen('state-changed', ev => { window.__chartState = ev.payload; if (isToday()) load(); });
  } catch (e) {
    console.error('listen state-changed failed:', e);
  }
  try {
    window.__chartState = await invoke('cmd_get_state');
  } catch (e) {
    console.error('get_state failed:', e);
  }
  try {
    await load();
  } catch (e) {
    console.error('load failed:', e);
  }
})();

