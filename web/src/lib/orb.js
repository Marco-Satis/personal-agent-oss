// The sphere of neurons: the one signature moment of the app (canvas, no library).
// States: idle, listen, think, speak. Colours come from the --orb-* tokens, so it follows the theme.
// It stands still for reduced motion and while paused, and it stops drawing when the tab is hidden.
const reduceQuery = matchMedia('(prefers-reduced-motion: reduce)');

const P = {
  idle:   { amp: .25, speed: .45, glow: .35, pulse: .05, ring: 0, talk: 0, squeeze: 0, r: 0, g: 0, b: 0 },
  listen: { amp: .55, speed: .1,  glow: .9,  pulse: 0,   ring: 1, talk: 0, squeeze: 1, r: 0, g: 0, b: 0 },
  think:  { amp: .4,  speed: 2.8, glow: 1,   pulse: .9,  ring: 0, talk: 0, squeeze: 0, r: 0, g: 0, b: 0 },
  speak:  { amp: 1,   speed: .45, glow: 1,   pulse: 0,   ring: 0, talk: 1, squeeze: 0, r: 0, g: 0, b: 0 },
};
const hex = (h) => { h = h.trim().replace('#', ''); return [0, 2, 4].map((i) => parseInt(h.slice(i, i + 2), 16) || 0); };
const lerp = (a, b, t) => a + (b - a) * t;
const level = (t) => Math.min(1, Math.max(0, 0.45 + 0.35 * Math.sin(t * 9.3) + 0.25 * Math.sin(t * 23.7) + 0.2 * Math.sin(t * 3.1)));

const N = 360;
const pts = [];
for (let i = 0; i < N; i++) {
  const y = 1 - (i / (N - 1)) * 2, r = Math.sqrt(1 - y * y), th = i * 2.39996;
  pts.push([Math.cos(th) * r, y, Math.sin(th) * r]);
}
const nb = pts.map((p, i) => pts
  .map((q, j) => [j, (p[0] - q[0]) ** 2 + (p[1] - q[1]) ** 2 + (p[2] - q[2]) ** 2])
  .filter((x) => x[0] !== i).sort((a, b) => a[1] - b[1]).slice(0, 3).map((x) => x[0]));

let state = 'idle', cur = null, HI = [255, 255, 255], GLOW = [18, 48, 58];
let stages = [], lead = null;
const pulses = [];
let rot = 0, lastT = 0, lastNow = null, running = false, paused = false, frozenT = 2;
const t0 = { value: performance.now() };
const BLEND_S = 0.15; // a change of state settles in about 3 x BLEND_S seconds, at any frame rate

const still = () => reduceQuery.matches || paused;

export function refreshColors() {
  const cs = getComputedStyle(document.documentElement);
  for (const k of Object.keys(P)) {
    const [r, g, b] = hex(cs.getPropertyValue('--orb-' + k));
    Object.assign(P[k], { r, g, b });
  }
  HI = hex(cs.getPropertyValue('--orb-hi'));
  GLOW = hex(cs.getPropertyValue('--orb-glow'));
  if (!cur) cur = { ...P.idle };
  kick();
}

function size(st) {
  const r = st.el.getBoundingClientRect(), d = 2;
  const w = Math.max(1, Math.round(r.width * d)), h = Math.max(1, Math.round(r.height * d));
  if (st.canvas.width !== w || st.canvas.height !== h) { st.canvas.width = w; st.canvas.height = h; }
  return [w, h];
}

function draw(st, t, w, h) {
  const g = st.ctx, cx = w / 2, cy = h / 2, lv = level(t), C = `${cur.r | 0},${cur.g | 0},${cur.b | 0}`;
  const talkLv = cur.talk * lv, small = w < 160, ps = small ? 0.8 : w / 500;
  const R = Math.min(w, h) * 0.33 * (1 - 0.05 * cur.squeeze);
  g.clearRect(0, 0, w, h);
  const halo = g.createRadialGradient(cx, cy, R * 0.2, cx, cy, R * 1.45);
  halo.addColorStop(0, `rgba(${GLOW.join(',')},${0.9 * (0.6 + 0.4 * cur.glow)})`);
  halo.addColorStop(1, `rgba(${GLOW.join(',')},0)`);
  g.fillStyle = halo; g.fillRect(0, 0, w, h);
  const a = rot, b = 0.35 + Math.sin(t * 0.2) * 0.15, ca = Math.cos(a), sa = Math.sin(a), cb = Math.cos(b), sb = Math.sin(b);
  const pr = pts.map(([x, y, z], i) => {
    const breathe = 1 + 0.015 * Math.sin(t * 1.6 + i * 0.7);
    const X = x * ca - z * sa; let Z = x * sa + z * ca; const Y = y * cb - Z * sb; Z = y * sb + Z * cb;
    const s = 1 / (1.9 - Z * 0.6);
    let lit = cur.ring > 0.02 ? 0.3 * cur.ring * lv * Math.max(0, Z) : 0;
    if (cur.talk > 0.02) lit = 0.35 * talkLv * (0.5 + 0.5 * Math.sin(i * 12.9898 + t * 14));
    return [cx + X * R * breathe * s * 1.4, cy + Y * R * breathe * s * 1.4, Z, lit];
  });
  g.lineWidth = Math.max(1, w / 600);
  const linkA = 0.06 + 0.12 * cur.pulse;
  if (!small) {
    for (let i = 0; i < N; i++) {
      for (const j of nb[i]) {
        if (j <= i) continue;
        const z = (pr[i][2] + pr[j][2]) / 2;
        g.strokeStyle = `rgba(${C},${linkA + 0.16 * (z + 1) / 2})`;
        g.beginPath(); g.moveTo(pr[i][0], pr[i][1]); g.lineTo(pr[j][0], pr[j][1]); g.stroke();
      }
    }
  }
  if (st === lead) {
    if (!still() && Math.random() < 0.02 + 0.9 * cur.pulse) {
      for (let n = 0; n < 1 + 3 * cur.pulse; n++) { const i = Math.floor(Math.random() * N); pulses.push({ i, j: nb[i][0], t0: t }); }
    }
    if (pulses.length > 160) pulses.splice(0, pulses.length - 160);
  }
  for (let k = pulses.length - 1; k >= 0; k--) {
    const p = pulses[k], f = (t - p.t0) * (2.5 + 5 * cur.pulse);
    if (f > 1) {
      if (st === lead) {
        if (Math.random() < .75) { p.i = p.j; p.j = nb[p.j][Math.floor(Math.random() * 3)]; p.t0 = t; } else pulses.splice(k, 1);
      }
      continue;
    }
    const A = pr[p.i], B = pr[p.j];
    g.fillStyle = `rgb(${HI.join(',')})`; g.shadowColor = `rgb(${C})`; g.shadowBlur = small ? 4 : 10;
    g.beginPath(); g.arc(lerp(A[0], B[0], f), lerp(A[1], B[1], f), Math.max(1.2, w / 230), 0, 7); g.fill(); g.shadowBlur = 0;
  }
  for (let q = 0; q < N; q += small ? 3 : 1) {
    const [x, y, z, lit] = pr[q], s = (z + 1) / 2, wl = Math.min(1, .45 * s + .6 * lit);
    g.fillStyle = `rgba(${lerp(cur.r, HI[0], wl) | 0},${lerp(cur.g, HI[1], wl) | 0},${lerp(cur.b, HI[2], wl) | 0},${Math.min(1, 0.3 + 0.7 * s + 0.5 * lit)})`;
    g.beginPath(); g.arc(x, y, (0.8 + 1.8 * s) * (1 + 0.6 * lit) * ps, 0, 7); g.fill();
  }
  if (cur.ring > 0.02) {
    g.strokeStyle = `rgba(${C},${0.45 * cur.ring})`; g.lineWidth = Math.max(1.5, w / 220);
    g.beginPath(); g.arc(cx, cy, R * (1.28 + 0.05 * lv), 0, 7); g.stroke();
  }
  if (cur.pulse > 0.3) {
    for (let k = 0; k < 3; k++) {
      const an = t * 4 + k * 2.09; g.fillStyle = `rgba(${C},${cur.pulse})`;
      g.beginPath(); g.arc(cx + Math.cos(an) * R * 1.32, cy + Math.sin(an) * R * 0.66, Math.max(1.5, w / 120), 0, 7); g.fill();
    }
  }
}

function frame(now) {
  running = false;
  if (!cur) return;
  const vis = stages.filter((st) => st.el.offsetParent !== null);
  const st0 = still() || vis.every((st) => st.still), t = st0 ? frozenT : (now - t0.value) / 1000, tgt = P[state];
  const dt = lastNow === null ? 0 : Math.min(0.1, Math.max(0, (now - lastNow) / 1000));
  lastNow = now;
  const k = st0 ? 1 : 1 - Math.exp(-dt / BLEND_S); // a still frame shows the target state, not a step towards it
  for (const key in cur) cur[key] = lerp(cur[key], tgt[key], k);
  rot += Math.min(0.05, Math.max(0, t - lastT)) * cur.speed * 0.6; lastT = t;
  lead = vis[0] || null;
  for (const st of vis) { const [w, h] = size(st); draw(st, t, w, h); }
  if (!st0 && !document.hidden && vis.length) { running = true; requestAnimationFrame(frame); }
}

function kick() {
  if (!running && cur && stages.length) { running = true; requestAnimationFrame(frame); }
}

document.addEventListener('visibilitychange', () => { if (!document.hidden) { lastNow = null; kick(); } });
addEventListener('resize', kick);
reduceQuery.addEventListener('change', kick);
matchMedia('(prefers-color-scheme: dark)').addEventListener('change', refreshColors);

// A stage is an element the canvas is placed in. A `still` stage shows one resting picture and never moves by itself.
// Returns the function that removes it again.
export function addStage(el, { still: resting = false } = {}) {
  const canvas = document.createElement('canvas');
  canvas.setAttribute('aria-hidden', 'true');
  el.append(canvas);
  const stage = { el, canvas, ctx: canvas.getContext('2d'), still: resting };
  stages.push(stage);
  refreshColors();
  return () => { stages = stages.filter((s) => s !== stage); canvas.remove(); };
}

export function setOrbState(next) {
  if (P[next]) { state = next; kick(); }
}

export function setPaused(value) {
  const now = performance.now();
  if (value && !paused) frozenT = (now - t0.value) / 1000;
  else if (!value && paused) { t0.value = now - frozenT * 1000; lastNow = null; }
  paused = value;
  kick();
}

export const isPaused = () => paused;
export const prefersReducedMotion = () => reduceQuery.matches;
