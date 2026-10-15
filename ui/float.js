/* 喝水提醒 v3 · 灵动桌面萌宠（微交互摸摸头 + 边缘吸附探头 + 气泡胶囊 + 水波注入） */
const { getCurrentWindow } = window.__TAURI__.window;
const win = getCurrentWindow();

const STAGE_IMG = {
  s1: 'assets/tom/stage1_thirsty.png',
  s2: 'assets/tom/stage2_want.png',
  s3: 'assets/tom/stage3_half.png',
  s4: 'assets/tom/stage4_bliss.png',
  sleep: 'assets/tom/sleep.png',
  peek: 'assets/tom/peek.png',
};
const DRINK_FRAMES = Array.from({ length: 8 }, (_, i) => `assets/tom/drink/drink_${i + 1}.png`);

const imgCache = new Map();
function loadImg(src) {
  if (!imgCache.has(src)) {
    imgCache.set(src, new Promise((res, rej) => {
      const im = new Image();
      im.onload = () => res(im);
      im.onerror = rej;
      im.src = src;
    }));
  }
  return imgCache.get(src);
}
Object.values(STAGE_IMG).concat(DRINK_FRAMES).forEach(s => loadImg(s).catch(() => {}));

const canvas = document.getElementById('tom-canvas');
const ctx = canvas.getContext('2d');
const badgeEl = document.getElementById('remind-badge');
const bubbleEl = document.getElementById('remind-bubble');
const pourEl = document.getElementById('pour-count');
const ctxCapsules = document.getElementById('ctx-capsules');
const dismissMask = document.getElementById('dismiss-mask');
const textLayer = document.getElementById('float-text-layer');
const progressChip = document.getElementById('progress-chip');
const pourGauge = document.getElementById('pour-gauge');
const waveCanvas = document.getElementById('pour-wave-canvas');
const waveCtx = waveCanvas ? waveCanvas.getContext('2d') : null;
const floatRoot = document.getElementById('float-root');
const tomWrapper = document.getElementById('tom-wrapper');

let S = null;
let animLevel = 'normal';
let curStageKey = '';
let animRunning = false;
let remindOn = false;
let snappedEdge = null; // 'left' | 'right' | null
let isPeeking = false;
let isProgrammaticMoving = false;
let isMouseInside = false;
let tuckTimer = null;

// ---------- Web Audio API 仿真极简水声与提示音（0KB外部体积） ----------
class SoundFx {
  constructor() {
    this.ctx = null;
  }
  init() {
    if (!this.ctx) {
      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      if (AudioCtx) this.ctx = new AudioCtx();
    }
    if (this.ctx && this.ctx.state === 'suspended') {
      this.ctx.resume().catch(() => {});
    }
  }
  // 气泡注水音
  bubble(freq = 420) {
    this.init();
    if (!this.ctx) return;
    try {
      const osc = this.ctx.createOscillator();
      const gain = this.ctx.createGain();
      const now = this.ctx.currentTime;
      osc.type = 'sine';
      osc.frequency.setValueAtTime(freq, now);
      osc.frequency.exponentialRampToValueAtTime(freq * 1.5, now + 0.08);
      gain.gain.setValueAtTime(0.08, now);
      gain.gain.exponentialRampToValueAtTime(0.001, now + 0.08);
      osc.connect(gain);
      gain.connect(this.ctx.destination);
      osc.start(now);
      osc.stop(now + 0.09);
    } catch (e) {}
  }
  // 满杯清脆音（叮~）
  ding() {
    this.init();
    if (!this.ctx) return;
    try {
      const osc = this.ctx.createOscillator();
      const gain = this.ctx.createGain();
      const now = this.ctx.currentTime;
      osc.type = 'triangle';
      osc.frequency.setValueAtTime(880, now);
      osc.frequency.setValueAtTime(1760, now + 0.05);
      gain.gain.setValueAtTime(0.12, now);
      gain.gain.exponentialRampToValueAtTime(0.001, now + 0.45);
      osc.connect(gain);
      gain.connect(this.ctx.destination);
      osc.start(now);
      osc.stop(now + 0.5);
    } catch (e) {}
  }
}
const sfx = new SoundFx();

// ---------- 绘制核心（纯净 Tom，无多余异样圆环） ----------
const CX = 110, CY = 80, TOM = 114; // backing store 2x (canvas 220x200 -> css 110x100)

function drawTom(img, o = {}) {
  const { alpha = 1, dx = 0, dy = 0, sx = 1, sy = 1, clear = true } = o;
  if (clear) ctx.clearRect(0, 0, canvas.width, canvas.height);
  if (!img) return;
  ctx.save();
  ctx.globalAlpha = Math.max(0, Math.min(1, alpha));
  ctx.translate(CX + dx * 2, CY + dy * 2);
  ctx.scale(sx, sy);
  ctx.drawImage(img, -TOM / 2, -TOM / 2, TOM, TOM);
  ctx.restore();
}

function drawTomBlend(imgA, imgB, t, o = {}) {
  ctx.clearRect(0, 0, canvas.width, canvas.height);
  if (imgA && t < 1) {
    drawTom(imgA, { ...o, alpha: (1 - t) * (o.alpha ?? 1), clear: false });
  }
  if (imgB && t > 0) {
    drawTom(imgB, { ...o, alpha: t * (o.alpha ?? 1), clear: false });
  }
}

function stageImage() {
  const key = S ? (S.is_lunch ? 'sleep' : S.stage) : 's1';
  return loadImg(STAGE_IMG[key] || STAGE_IMG.s1);
}

async function redrawStage() {
  if (animRunning) return;
  try {
    if (snappedEdge) {
      const img = await loadImg(STAGE_IMG.peek);
      const isRight = snappedEdge === 'right';
      const sx = isRight ? -1.08 : 1.08;
      const sy = 1.08;
      const dx = isRight ? 24 : -24;
      drawTom(img, { sx, sy, dx, dy: 1 });
    } else {
      drawTom(await stageImage());
    }
  } catch (e) {}
}

function refreshChrome() {
  if (!S) return;
  progressChip.textContent = `${S.drunk} / ${S.total} ml (${S.pct}%)`;
  canvas.classList.toggle('grayscale', !!S.paused);
  animLevel = S.anim_level || 'normal';
  const key = S.is_lunch ? 'sleep' : S.stage;
  if (key !== curStageKey) { curStageKey = key; redrawStage(); }
  else { redrawStage(); }
}

// ---------- 飘字与粒子 ----------
function floatText(text, color = '#58A6FF') {
  const el = document.createElement('div');
  el.className = 'float-text';
  el.textContent = text;
  el.style.color = color;
  el.style.left = (12 + Math.random() * 45) + 'px';
  el.style.top = '2px';
  textLayer.appendChild(el);
  setTimeout(() => el.remove(), 1700);
  while (textLayer.children.length > 7) textLayer.firstChild.remove();
}

// Feature 5: 摸摸头粒子漂浮动效
function spawnHearts(chars = ['💖', '✨', '🌸'], count = 3) {
  for (let i = 0; i < count; i++) {
    const p = document.createElement('div');
    p.className = 'heart-particle';
    p.textContent = chars[Math.floor(Math.random() * chars.length)];
    const startX = 25 + Math.random() * 55;
    const startY = 15 + Math.random() * 25;
    const driftX = (Math.random() - 0.5) * 45;
    p.style.setProperty('--dx', `${driftX}px`);
    p.style.left = `${startX}px`;
    p.style.top = `${startY}px`;
    textLayer.appendChild(p);
    setTimeout(() => p.remove(), 1200);
  }
}

// ---------- 动画播放器 ----------
function playSegments(segments) {
  return new Promise(resolve => {
    animRunning = true;
    const total = segments.reduce((a, s) => a + s.dur, 0);
    const t0 = performance.now();
    let acc = 0;
    const bounds = segments.map(s => (acc += s.dur));
    function frame(now) {
      const el = now - t0;
      if (el >= total) { animRunning = false; resolve(); return; }
      let i = bounds.findIndex(b => el < b);
      if (i < 0) i = segments.length - 1;
      const start = i === 0 ? 0 : bounds[i - 1];
      try { segments[i].render(Math.min(1, (el - start) / segments[i].dur)); } catch (e) {}
      requestAnimationFrame(frame);
    }
    requestAnimationFrame(frame);
  });
}

// 参考 tray_reminder.py:4381 _anim_timeline 完整物理节奏与平滑补间
async function playDrinkAnim(amount, reached) {
  if (animRunning) return;
  // 如果吸附在边缘，先完整探出窗口，保证喝水画面 100% 完整露出来
  if (snappedEdge) {
    clearTimeout(tuckTimer);
    await ensurePeekOut();
  }
  animRunning = true;
  try {
    const stageIm = await stageImage();
    const frames = [];
    for (const f of DRINK_FRAMES) { try { frames.push(await loadImg(f)); } catch (e) {} }
    if (frames.length === 0) { floatText(`+${amount} ml`); return; }

    const segs = [];
    const sip = amount <= 50;
    const gulp = amount > 250;
    const speed = sip ? 0.9 : 1.0;
    const TWEEN_MS = 28 * 3;

    function addCross(imgA, imgB, durMs = TWEEN_MS, dy = 0) {
      segs.push({
        dur: durMs,
        render: t => drawTomBlend(imgA, imgB, t, { dy })
      });
    }

    // 1) 起势蓄力
    segs.push({ dur: 55, render: t => drawTom(stageIm, { sx: 1.03, sy: 0.95 }) });
    segs.push({ dur: 65, render: t => drawTom(stageIm, { sx: 1.06, sy: 0.90 }) });
    segs.push({ dur: 50, render: t => drawTom(stageIm, { sx: 0.97, sy: 1.05, dy: -3 }) });

    // 半空中平滑叠化到端杯
    segs.push({
      dur: TWEEN_MS,
      render: t => {
        const rise = -4 + 1 * t;
        drawTomBlend(stageIm, frames[0], t, { dy: rise });
      }
    });
    segs.push({ dur: 40, render: t => drawTom(frames[0], { dy: -2 }) });
    segs.push({ dur: 40, render: t => drawTom(frames[0], { dy: -1 }) });

    // 2) 端杯、看杯子
    const rhythm = [90, 140, 100, 120];
    for (let i = 0; i < 4; i++) {
      segs.push({ dur: rhythm[i] * speed, render: t => drawTom(frames[i]) });
      addCross(frames[i], frames[i + 1]);
    }

    // 3) 仰头喝
    const gulps = sip ? 1 : (gulp ? 3 : 2);
    for (let g = 0; g < gulps; g++) {
      segs.push({ dur: (g === 0 ? 160 : 120), render: t => drawTom(frames[4]) });
      addCross(frames[4], frames[5]);
      if (gulp) {
        for (const dx of [-1, 1, -1, 1]) {
          segs.push({ dur: 55, render: t => drawTom(frames[5], { dx }) });
        }
      } else {
        segs.push({ dur: sip ? 140 : 200, render: t => drawTom(frames[5]) });
      }
      if (g < gulps - 1) {
        addCross(frames[5], frames[4]);
      }
    }
    addCross(frames[5], frames[6]);

    // 4) 放杯
    segs.push({ dur: 170, render: t => drawTom(frames[6]) });
    addCross(frames[6], frames[7]);
    segs.push({ dur: 260, render: t => drawTom(frames[7]) });

    // 5) 跳起回弹
    segs.push({ dur: 40, render: t => drawTom(frames[7], { dy: -2 }) });
    segs.push({ dur: 40, render: t => drawTom(frames[7], { dy: -4 }) });
    segs.push({
      dur: TWEEN_MS + 20,
      render: t => {
        const peak = -5 - Math.sin(Math.PI * t);
        drawTomBlend(frames[7], stageIm, t, { dy: peak });
      }
    });
    segs.push({ dur: 40, render: t => drawTom(stageIm, { dy: -4 }) });
    segs.push({ dur: 40, render: t => drawTom(stageIm, { dy: -2 }) });
    segs.push({ dur: 60, render: t => drawTom(stageIm, { sx: 1.06, sy: 0.92 }) });
    segs.push({ dur: 60, render: t => drawTom(stageIm, { sx: 0.98, sy: 1.03 }) });
    segs.push({ dur: 40, render: t => drawTom(stageIm) });

    // 6) 达标连蹦
    if (reached && animLevel !== 'quiet') {
      for (let b = 0; b < 2; b++) {
        segs.push({ dur: 55, render: t => drawTom(stageIm, { sx: 1.05, sy: 0.93 }) });
        segs.push({
          dur: 260,
          render: t => {
            const dy = -Math.round(9 * Math.sin(Math.PI * t));
            drawTom(stageIm, { dy });
          }
        });
        segs.push({ dur: 60, render: t => drawTom(stageIm, { sx: 1.04, sy: 0.95 }) });
        segs.push({ dur: 80, render: t => drawTom(stageIm) });
      }
    }

    await playSegments(segs);
    floatText(`+${amount} ml`);
    if (reached) {
      setTimeout(() => {
        floatText('嗝~ 达标啦！', '#3FB950');
        spawnHearts(['🎉', '✨', '💖', '🌟'], 5);
      }, 500);
    }
  } finally {
    animRunning = false;
    redrawStage();
    // 喝完水后，若处于边缘吸附状态，等待 1 秒让用户看清喝饱满足表情，再平滑缩回边缘
    if (snappedEdge) {
      clearTimeout(tuckTimer);
      tuckTimer = setTimeout(async () => {
        if (!isMouseInside && !isMenuOpen() && !animRunning && !pouring) {
          progressChip.classList.remove('chip-visible');
          progressChip.classList.add('chip-hidden');
          await tuckIn();
        }
      }, 1000);
    }
  }
}

// ---------- Feature 5: 微交互与摸摸头（情绪多态反馈 + 软糖果冻弹力） ----------
function poke() {
  if (animRunning || animLevel === 'quiet') return;
  const c = canvas;
  c.classList.remove('pet-squash');
  void c.offsetWidth;
  c.classList.add('pet-squash');

  if (snappedEdge) {
    const peekWords = [
      '嘿嘿，偷看你工作呢 👀',
      '被抓到啦！快喝水！🥤',
      '喵呜~ 在边边陪着你~',
      '摸摸头~ 记得补水哦！💖',
      '抓到一只偷看的小猫咪~ ✨',
      '呼噜噜...被摸头好舒服~ 🐾'
    ];
    floatText(peekWords[Math.floor(Math.random() * peekWords.length)], '#58A6FF');
    spawnHearts(['👀', '✨', '💖', '🐾', '🌸'], 3);
    sfx.ding();
    peekOut();
    return;
  }

  if (S && S.is_lunch) {
    const sleepWords = ['Zzz... 呼噜噜~', '别吵...让我再眯会儿 😴', '好困呀 (打哈欠)', '呼~ 呼~ 💤'];
    floatText(sleepWords[Math.floor(Math.random() * sleepWords.length)], '#A5D6FF');
    spawnHearts(['💤', '🌙', '✨'], 3);
  } else if (S && S.pct >= 100) {
    const blissWords = ['喵呜~ 喝饱饱啦！💖', '摸摸头~ 最喜欢你啦！', '今天满分！超有活力~ ✨', '呼噜呼噜 (满足打滚)', '咕噜~ 舒服！'];
    floatText(blissWords[Math.floor(Math.random() * blissWords.length)], '#3FB950');
    spawnHearts(['💖', '💗', '✨', '🎉', '🌟'], 4);
    sfx.ding();
  } else if (S && S.stage === 's1') {
    const thirstyWords = ['口好渴呀... 🥺', '快给我倒杯水嘛~', '喉咙冒烟啦...', '咕噜噜...想喝水'];
    floatText(thirstyWords[Math.floor(Math.random() * thirstyWords.length)], '#F85149');
    spawnHearts(['💧', '💦'], 2);
  } else if (S && S.stage === 's2') {
    const wantWords = ['该补水咯~ 🥤', '想来一杯！', '再来点水我就精神啦！', '吨吨吨~'];
    floatText(wantWords[Math.floor(Math.random() * wantWords.length)], '#79C0FF');
    spawnHearts(['💧', '✨'], 2);
  } else {
    const normalWords = ['嘿！', '干嘛戳我~ 🐱', '摸摸头，今天也要多喝水呀！', '喵呜~', '工作辛苦啦，喝口水休息下~'];
    floatText(normalWords[Math.floor(Math.random() * normalWords.length)], '#58A6FF');
    spawnHearts(['✨', '⭐'], 2);
  }
}

function idleAnim() {
  if (animRunning || animLevel === 'quiet' || pouring || remindOn || snappedEdge) return scheduleIdle();
  if (document.hidden) return scheduleIdle();
  const r = Math.random();
  if (r < 0.5) {
    const c = canvas;
    c.classList.remove('shake'); void c.offsetWidth; c.classList.add('shake');
  } else {
    stageImage().then(im => playSegments([
      { dur: 260, render: t => drawTom(im, { dy: -10 * Math.sin(Math.PI * t) }) },
    ]).then(() => redrawStage()));
  }
  scheduleIdle();
}
function scheduleIdle() {
  const lo = animLevel === 'lively' ? 1600 : 2800;
  const hi = animLevel === 'lively' ? 3000 : 4600;
  setTimeout(idleAnim, lo + Math.random() * (hi - lo));
}

// ---------- 舒缓正弦波浪注入槽渲染（频率调缓、自然流体） ----------
let wavePhase = 0;
function drawPourWave(pct = 0) {
  if (!waveCtx || !waveCanvas) return;
  const W = waveCanvas.width;
  const H = waveCanvas.height;
  waveCtx.clearRect(0, 0, W, H);
  
  const fillH = Math.max(0, Math.min(H, (pct / 100) * H));
  if (fillH <= 0) return;
  
  const waterY = H - fillH;
  wavePhase += 0.04; // 舒缓波浪起伏速度
  
  waveCtx.save();
  waveCtx.beginPath();
  waveCtx.moveTo(0, H);
  waveCtx.lineTo(0, waterY);
  for (let x = 0; x <= W; x++) {
    const y = waterY + Math.sin(x * 0.25 + wavePhase) * 1.2;
    waveCtx.lineTo(x, y);
  }
  waveCtx.lineTo(W, H);
  waveCtx.closePath();
  
  const grad = waveCtx.createLinearGradient(0, waterY, 0, H);
  grad.addColorStop(0, '#79C0FF');
  grad.addColorStop(1, '#1F6FEB');
  waveCtx.fillStyle = grad;
  waveCtx.fill();
  waveCtx.restore();
}

// ---------- 按住倒水 / 拖动 / 单击 ----------
let pressInfo = null;
let pouring = null;
let pourTimer = null;
let lastBubbleMs = 0;

const POUR_HOLD_MS = 700, POUR_STEP = 10, POUR_MAX = 100, POUR_INTERVAL_MS = 1000;

function calcPourMl(elapsedMs) {
  const steps = Math.floor(elapsedMs / POUR_INTERVAL_MS);
  return Math.min(POUR_MAX, Math.max(POUR_STEP, (steps + 1) * POUR_STEP));
}

let pourDrinkFrames = [];
Promise.all([loadImg('assets/tom/drink/drink_2.png'), loadImg('assets/tom/drink/drink_3.png')]).then(imgs => {
  pourDrinkFrames = imgs;
}).catch(() => {});

canvas.addEventListener('pointerdown', e => {
  if (e.button === 2) return;
  hideCtxCapsules();
  if (snappedEdge) peekOut();
  pressInfo = { x: e.clientX, y: e.clientY, t: Date.now(), dragged: false, poured: false };
  pourTimer = setTimeout(() => {
    if (pressInfo && !pressInfo.dragged) {
      pouring = { start: Date.now(), lastF: -1, reachedMax: false };
      pressInfo.poured = true;
      pourEl.classList.remove('hidden');
      pourGauge.classList.remove('hidden');
      sfx.bubble(380);
      pourTick();
    }
  }, POUR_HOLD_MS);
});

window.addEventListener('pointermove', e => {
  if (!pressInfo || e.buttons === 0) return;
  const dx = e.clientX - pressInfo.x, dy = e.clientY - pressInfo.y;
  if (!pressInfo.dragged && Math.hypot(dx, dy) > 6) {
    pressInfo.dragged = true;
    clearTimeout(pourTimer);
    pourEl.classList.add('hidden');
    pourGauge.classList.add('hidden');
    pouring = null;
    win.startDragging().catch(() => {});
  }
});

window.addEventListener('pointerup', async e => {
  if (!pressInfo) return;
  clearTimeout(pourTimer);
  const info = pressInfo;
  pressInfo = null;
  if (pouring) {
    const elapsed = Date.now() - pouring.start;
    const ml = calcPourMl(elapsed);
    pouring = null;
    pourEl.classList.add('hidden');
    pourGauge.classList.add('hidden');
    redrawStage();
    if (ml >= POUR_STEP) {
      sfx.bubble(520);
      await invoke('cmd_record', { amount: ml, kind: 'water' });
      floatText(`咕咚咕咚 +${ml} ml`, '#6FC3FF');
    }
    if (info.dragged) checkEdgeSnap();
    return;
  }
  if (info.dragged) {
    checkEdgeSnap();
    return;
  }
  if (Date.now() - info.t < POUR_HOLD_MS) poke();
});

function pourTick() {
  if (!pouring) return;
  const now = Date.now();
  const elapsed = now - pouring.start;
  const ml = calcPourMl(elapsed);
  const pct = Math.min(100, Math.round((ml / POUR_MAX) * 100));
  
  drawPourWave(pct);
  pourEl.textContent = (ml >= POUR_MAX ? '满了！' : `+${ml} ml`);
  pourEl.style.color = (ml >= POUR_MAX ? '#E3B341' : '#58A6FF');

  if (now - lastBubbleMs > 280 && ml < POUR_MAX) {
    lastBubbleMs = now;
    sfx.bubble(360 + ml * 2.5);
  }

  if (ml >= POUR_MAX && !pouring.reachedMax) {
    pouring.reachedMax = true;
    sfx.ding();
  }

  if (pourDrinkFrames.length >= 2) {
    const fIdx = Math.floor((elapsed / 1000) * 2) % 2;
    if (fIdx !== pouring.lastF) {
      pouring.lastF = fIdx;
      if (snappedEdge) {
        loadImg(STAGE_IMG.peek).then(img => {
          const isRight = snappedEdge === 'right';
          const sx = isRight ? -1.08 : 1.08;
          const sy = 1.08;
          const dx = isRight ? 24 : -24;
          const bobDy = (fIdx === 0 ? -4 : 2) + 1;
          drawTom(img, { sx, sy, dx, dy: bobDy });
        }).catch(() => {});
      } else {
        drawTom(pourDrinkFrames[fIdx]);
      }
    }
  }

  requestAnimationFrame(pourTick);
}

// ---------- Feature 6: 屏幕边缘吸附与探头 (Edge Snapping & Peeking) ----------


function animateWindowX(fromX, toX, y, dur = 220) {
  isProgrammaticMoving = true;
  return new Promise(resolve => {
    const t0 = performance.now();
    function step(now) {
      const progress = Math.min(1, (now - t0) / dur);
      const ease = 1 - Math.pow(1 - progress, 3); // easeOutCubic
      const curX = Math.round(fromX + (toX - fromX) * ease);
      invoke('cmd_set_window_pos', { label: 'float', x: curX, y }).catch(() => {});
      if (progress < 1) {
        requestAnimationFrame(step);
      } else {
        invoke('cmd_set_float_pos', { x: toX, y }).catch(() => {});
        setTimeout(() => { isProgrammaticMoving = false; }, 400);
        resolve();
      }
    }
    requestAnimationFrame(step);
  });
}

async function checkEdgeSnap(givenPos) {
  if (isProgrammaticMoving) return;
  try {
    const pos = givenPos || await win.outerPosition();
    const mon = await invoke('cmd_get_monitor_info');
    const scale = mon ? mon.scale_factor : (window.devicePixelRatio || 1);
    const screenX = mon ? mon.x : 0;
    const screenW = mon ? mon.width : Math.round(window.screen.availWidth * scale);
    
    // Tom 位于窗口内 left: 98px，宽 110px，右平切线在 208px
    const TOM_OFFSET = Math.round(98 * scale);
    const TOM_W = Math.round(110 * scale);
    const TOM_RIGHT_IN_WIN = Math.round(208 * scale);
    const PEEK_VISIBLE = Math.round(55 * scale); // 露出 55px 萌萌探头
    const SNAP_THRESH = Math.round(50 * scale);  // 50px 范围内吸附
    
    const tomLeft = pos.x + TOM_OFFSET;
    const tomRight = tomLeft + TOM_W;
    const screenLeft = screenX;
    const screenRight = screenX + screenW;
    
    if (tomLeft <= screenLeft + SNAP_THRESH) {
      // 靠左贴边
      snappedEdge = 'left';
      isPeeking = false;
      progressChip.classList.remove('chip-visible');
      progressChip.classList.add('chip-hidden');
      redrawStage();
      const targetWinX = screenLeft - TOM_OFFSET - (TOM_W - PEEK_VISIBLE);
      await animateWindowX(pos.x, targetWinX, pos.y);
      floatText('探出小脑瓜 👀', '#58A6FF');
    } else if (tomRight >= screenRight - SNAP_THRESH) {
      // 靠右贴边
      snappedEdge = 'right';
      isPeeking = false;
      progressChip.classList.remove('chip-visible');
      progressChip.classList.add('chip-hidden');
      redrawStage();
      const targetWinX = screenRight - TOM_RIGHT_IN_WIN + (TOM_W - PEEK_VISIBLE);
      await animateWindowX(pos.x, targetWinX, pos.y);
      floatText('探出小脑瓜 👀', '#58A6FF');
    } else {
      const wasSnapped = !!snappedEdge;
      snappedEdge = null;
      isPeeking = false;
      await invoke('cmd_set_float_pos', { x: pos.x, y: pos.y });
      if (wasSnapped) redrawStage();
    }
  } catch (e) {
    console.error('checkEdgeSnap err:', e);
  }
}

async function ensurePeekOut() {
  if (!snappedEdge) return;
  clearTimeout(tuckTimer);
  isPeeking = true;
  try {
    const pos = await win.outerPosition();
    const mon = await invoke('cmd_get_monitor_info');
    const scale = mon ? mon.scale_factor : (window.devicePixelRatio || 1);
    const screenX = mon ? mon.x : 0;
    const screenW = mon ? mon.width : Math.round(window.screen.availWidth * scale);
    const TOM_OFFSET = Math.round(98 * scale);
    const TOM_RIGHT_IN_WIN = Math.round(208 * scale);
    
    if (snappedEdge === 'left') {
      const targetWinX = screenX - TOM_OFFSET;
      await animateWindowX(pos.x, targetWinX, pos.y, 180);
    } else if (snappedEdge === 'right') {
      const targetWinX = screenX + screenW - TOM_RIGHT_IN_WIN;
      await animateWindowX(pos.x, targetWinX, pos.y, 180);
    }
  } catch (e) {}
}

async function peekOut() {
  if (!snappedEdge || isPeeking || isMenuOpen()) return;
  await ensurePeekOut();
}

async function tuckIn() {
  if (!snappedEdge || !isPeeking || isMouseInside || isMenuOpen() || animRunning || pouring) return;
  isPeeking = false;
  progressChip.classList.remove('chip-visible');
  progressChip.classList.add('chip-hidden');
  try {
    const pos = await win.outerPosition();
    const mon = await invoke('cmd_get_monitor_info');
    const scale = mon ? mon.scale_factor : (window.devicePixelRatio || 1);
    const screenX = mon ? mon.x : 0;
    const screenW = mon ? mon.width : Math.round(window.screen.availWidth * scale);
    const TOM_OFFSET = Math.round(98 * scale);
    const TOM_W = Math.round(110 * scale);
    const TOM_RIGHT_IN_WIN = Math.round(208 * scale);
    const PEEK_VISIBLE = Math.round(55 * scale);
    
    if (snappedEdge === 'left') {
      const targetWinX = screenX - TOM_OFFSET - (TOM_W - PEEK_VISIBLE);
      await animateWindowX(pos.x, targetWinX, pos.y, 220);
    } else if (snappedEdge === 'right') {
      const targetWinX = screenX + screenW - TOM_RIGHT_IN_WIN + (TOM_W - PEEK_VISIBLE);
      await animateWindowX(pos.x, targetWinX, pos.y, 220);
    }
  } catch (e) {}
}

// 悬停探头 & 进度展示（鼠标在上方时坚定停留，移走后才缩回）
function handlePointerEnter() {
  isMouseInside = true;
  clearTimeout(tuckTimer);
  progressChip.classList.remove('chip-hidden');
  progressChip.classList.add('chip-visible');
  if (snappedEdge && !isPeeking) {
    peekOut();
  }
}

function handlePointerLeave() {
  isMouseInside = false;
  clearTimeout(tuckTimer);
  tuckTimer = setTimeout(() => {
    if (isMouseInside || isMenuOpen() || pouring) return;
    progressChip.classList.remove('chip-visible');
    progressChip.classList.add('chip-hidden');
    if (snappedEdge && isPeeking) {
      tuckIn();
    }
  }, 650);
}

tomWrapper.addEventListener('pointerenter', handlePointerEnter);
tomWrapper.addEventListener('pointerleave', handlePointerLeave);
ctxCapsules.addEventListener('pointerenter', handlePointerEnter);
ctxCapsules.addEventListener('pointerleave', handlePointerLeave);
window.addEventListener('pointerleave', handlePointerLeave);

// ---------- 右键气泡胶囊菜单（固定左侧，直接出现，无任何弹跳动效） ----------
function isMenuOpen() {
  return !ctxCapsules.classList.contains('hidden');
}

function showCtxCapsules() {
  ctxCapsules.classList.remove('hidden');
  dismissMask.classList.remove('hidden');
}

function hideCtxCapsules() {
  ctxCapsules.classList.add('hidden');
  dismissMask.classList.add('hidden');
}

canvas.addEventListener('contextmenu', async e => {
  e.preventDefault();
  if (snappedEdge === 'left') {
    await peekOut();
  }
  showCtxCapsules();
});

// 点击空白透明遮罩或外部随时收起菜单
dismissMask.addEventListener('pointerdown', e => {
  e.preventDefault();
  hideCtxCapsules();
});

document.addEventListener('pointerdown', e => {
  if (isMenuOpen() && !ctxCapsules.contains(e.target) && e.target !== canvas) {
    hideCtxCapsules();
  }
});

window.addEventListener('keydown', e => {
  if (e.key === 'Escape') hideCtxCapsules();
});

ctxCapsules.addEventListener('click', async e => {
  const btn = e.target.closest('.capsule-btn');
  if (!btn) return;
  hideCtxCapsules();
  const action = btn.dataset.action;
  const amt = parseInt(btn.dataset.amt, 10);
  if (action === 'chart') {
    await invoke('cmd_show_window', { label: 'chart' });
  } else if (action === 'custom') {
    await invoke('cmd_show_window', { label: 'custom' });
  } else if (action === 'drink' || !isNaN(amt)) {
    const val = isNaN(amt) ? 0 : amt;
    if (val > 0) {
      sfx.bubble(460);
      if (snappedEdge) {
        clearTimeout(tuckTimer);
        await ensurePeekOut();
      }
      await invoke('cmd_record', { amount: val, kind: 'water' });
    }
  }
});

// ---------- Tom 举牌提醒 ----------
async function onTomRemind(ev) {
  const { stage, title, sug } = ev.payload;
  if (stage === 99) { // 结束
    remindOn = false;
    badgeEl.classList.add('hidden');
    bubbleEl.classList.add('hidden');
    progressChip.classList.remove('pulse');
    canvas.classList.remove('shake');
    return;
  }
  remindOn = true;
  // 提醒时若贴边自动探头出来
  peekOut();

  if (stage === 0) {
    badgeEl.classList.remove('hidden');
    progressChip.classList.add('pulse');
    canvas.classList.remove('shake'); void canvas.offsetWidth; canvas.classList.add('shake');
    floatText(title || '该喝水啦', '#F0883E');
  } else if (stage === 1) {
    badgeEl.classList.add('hidden');
    document.getElementById('bubble-title').textContent = `${title || '该喝水啦'}，来一杯？`;
    document.getElementById('bubble-drink').textContent = `喝了 ${sug} ml`;
    document.getElementById('bubble-drink').onclick = async () => {
      await invoke('cmd_record', { amount: sug, kind: 'water' });
      onTomRemind({ payload: { stage: 99 } });
    };
    document.getElementById('bubble-snooze').onclick = async () => {
      await invoke('cmd_snooze', { minutes: 10 });
      floatText('好，10 分钟后', '#8B949E');
      onTomRemind({ payload: { stage: 99 } });
    };
    bubbleEl.classList.remove('hidden');
  }
}

// ---------- 初始化启动 ----------
(async () => {
  redrawStage();
  try { await listen('tom-remind', onTomRemind); } catch (e) {}
  try {
    await listen('float-drag-end', ev => {
      checkEdgeSnap(ev.payload);
    });
  } catch (e) {}
  try {
    await listen('drink-anim', ev => {
      const { amount, reached } = ev.payload || {};
      if (amount > 0) playDrinkAnim(amount, !!reached);
    });
  } catch (e) {}
  try {
    await initState(s => { S = s; refreshChrome(); });
  } catch (e) {}
  redrawStage();
  scheduleIdle();

  if (!localStorage.getItem('floatDemo_v3')) {
    localStorage.setItem('floatDemo_v3', '1');
    setTimeout(() => {
      poke();
      setTimeout(() => floatText('把我拖到屏幕边缘可以吸附探头哦~', '#8B949E'), 800);
    }, 1500);
  }
})();
