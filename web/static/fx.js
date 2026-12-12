/* Animated backgrounds. window.FX.set(theme) starts / changes the animation, FX.tint(theme) only recolours. */
(() => {
  'use strict';
  const cv = document.getElementById('bg-fx');
  const ctx = cv.getContext('2d');
  const grad = document.getElementById('bg-gradient');
  const reduce = window.matchMedia('(prefers-reduced-motion: reduce)');

  let kind = 'none', speed = 1, density = 1, dark = true;
  let cols = [[139, 92, 246], [34, 211, 238], [244, 114, 182]];
  let W = 2, H = 2, dpr = 1, raf = 0, last = 0;
  let parts = [], stars = [];
  const mouse = { x: -9999, y: -9999 };

  const hex = (h) => { const n = parseInt(h.slice(1), 16); return [(n >> 16) & 255, (n >> 8) & 255, n & 255]; };
  const rgba = (c, a) => `rgba(${c[0]},${c[1]},${c[2]},${a})`;
  const rnd = (a, b) => a + Math.random() * (b - a);

  function build() {
    const area = innerWidth * innerHeight;
    parts = Array.from({ length: Math.max(24, Math.min(170, Math.round(area / 13000 * density))) }, (_, i) => ({
      x: Math.random() * W, y: Math.random() * H, vx: rnd(-1, 1), vy: rnd(-1, 1), c: i % 3, r: rnd(1.1, 2.4),
    }));
    stars = Array.from({ length: Math.round(240 * density) }, (_, i) => ({
      x: rnd(-1, 1), y: rnd(-1, 1), z: rnd(0.04, 1), c: i % 4,
    }));
  }

  function resize() {
    dpr = kind === 'aurora' ? 0.35 : Math.min(window.devicePixelRatio || 1, 1.5);
    W = cv.width = Math.max(2, Math.ceil(innerWidth * dpr));
    H = cv.height = Math.max(2, Math.ceil(innerHeight * dpr));
    build();
    if (reduce.matches && kind !== 'none' && kind !== 'gradient') frame(performance.now(), 0);
  }

  function aurora(ts) {
    const t = ts * 0.00022 * speed;
    ctx.globalCompositeOperation = dark ? 'lighter' : 'source-over';
    const R = Math.max(W, H) * 0.45;
    for (let i = 0; i < 5; i++) {
      const c = cols[i % 3];
      const x = W * (0.5 + 0.42 * Math.sin(t * (0.7 + i * 0.23) + i * 1.7));
      const y = H * (0.5 + 0.4 * Math.cos(t * (0.55 + i * 0.19) + i * 2.3));
      const r = R * (0.7 + 0.1 * (i % 3));
      const g = ctx.createRadialGradient(x, y, 0, x, y, r);
      g.addColorStop(0, rgba(c, dark ? 0.42 : 0.34));
      g.addColorStop(1, rgba(c, 0));
      ctx.fillStyle = g;
      ctx.fillRect(0, 0, W, H);
    }
  }

  function particles() {
    const link = 135 * dpr, sp = speed * dpr * 0.45;
    const mx = mouse.x * dpr, my = mouse.y * dpr;
    for (const p of parts) {
      p.x += p.vx * sp; p.y += p.vy * sp;
      if (p.x < -10) p.x = W + 10; else if (p.x > W + 10) p.x = -10;
      if (p.y < -10) p.y = H + 10; else if (p.y > H + 10) p.y = -10;
    }
    ctx.lineWidth = Math.max(1, dpr);
    for (let i = 0; i < parts.length; i++) {
      const a = parts[i];
      for (let j = i + 1; j < parts.length; j++) {
        const b = parts[j], dx = a.x - b.x, dy = a.y - b.y, d2 = dx * dx + dy * dy;
        if (d2 < link * link) {
          ctx.strokeStyle = rgba(cols[a.c], (1 - Math.sqrt(d2) / link) * 0.45);
          ctx.beginPath(); ctx.moveTo(a.x, a.y); ctx.lineTo(b.x, b.y); ctx.stroke();
        }
      }
      const dx = a.x - mx, dy = a.y - my, d = Math.hypot(dx, dy);
      if (d < link * 1.3) {
        ctx.strokeStyle = rgba(cols[(a.c + 1) % 3], (1 - d / (link * 1.3)) * 0.7);
        ctx.beginPath(); ctx.moveTo(a.x, a.y); ctx.lineTo(mx, my); ctx.stroke();
      }
      ctx.fillStyle = rgba(cols[a.c], 0.85);
      ctx.beginPath(); ctx.arc(a.x, a.y, a.r * dpr, 0, 6.2832); ctx.fill();
    }
  }

  function starfield(dt) {
    const cx = W / 2, cy = H / 2, k = Math.max(W, H) * 0.55, v = dt * 0.00014 * speed;
    ctx.lineCap = 'round';
    for (const s of stars) {
      const z0 = s.z;
      s.z -= v * (0.5 + (1 - s.z));
      if (s.z <= 0.03) { s.x = rnd(-1, 1); s.y = rnd(-1, 1); s.z = 1; continue; }
      const x1 = cx + (s.x / s.z) * k * 0.28, y1 = cy + (s.y / s.z) * k * 0.28;
      const x0 = cx + (s.x / z0) * k * 0.28, y0 = cy + (s.y / z0) * k * 0.28;
      const a = Math.min(1, (1 - s.z) * 1.4);
      ctx.strokeStyle = (s.c === 0 && dark) ? `rgba(255,255,255,${a})` : rgba(cols[s.c % 3], a);
      ctx.lineWidth = (1 - s.z) * 2.4 * dpr + 0.3;
      ctx.beginPath(); ctx.moveTo(x0, y0); ctx.lineTo(x1, y1); ctx.stroke();
    }
  }

  function waves(ts) {
    const t = ts * 0.0006 * speed;
    for (let i = 0; i < 4; i++) {
      const c = cols[i % 3];
      const baseY = H * (0.56 + 0.1 * i), amp = H * (0.05 + 0.012 * i), k = (1.6 + i * 0.6) * Math.PI * 2 / W;
      const g = ctx.createLinearGradient(0, baseY - amp, 0, H);
      g.addColorStop(0, rgba(c, 0.32)); g.addColorStop(1, rgba(c, 0.03));
      ctx.fillStyle = g;
      ctx.beginPath(); ctx.moveTo(0, H);
      const step = Math.max(4, 7 * dpr);
      for (let x = 0; x <= W + step; x += step) {
        ctx.lineTo(x, baseY + Math.sin(x * k + t * (1 + i * 0.35) + i) * amp + Math.sin(x * k * 0.5 - t * 0.8) * amp * 0.6);
      }
      ctx.lineTo(W, H); ctx.closePath(); ctx.fill();
    }
  }

  function frame(ts, dt) {
    ctx.globalCompositeOperation = 'source-over';
    ctx.clearRect(0, 0, W, H);
    if (kind === 'aurora') aurora(ts);
    else if (kind === 'particles') particles();
    else if (kind === 'stars') starfield(dt);
    else if (kind === 'waves') waves(ts);
  }

  function loop(ts) {
    frame(ts, Math.min(60, ts - last));
    last = ts;
    raf = requestAnimationFrame(loop);
  }

  function tint(t) {
    cols = [hex(t.accent), hex(t.accent2), hex(t.accent3)];
    if (reduce.matches && kind !== 'none' && kind !== 'gradient') frame(performance.now(), 0);
  }

  function set(t) {
    const nk = t.anim, ns = t.animSpeed, nd = t.animDensity, ndark = t.mode === 'dark';
    const same = nk === kind && ns === speed && nd === density && ndark === dark;
    tint(t);
    if (same) return;
    kind = nk; speed = ns; density = nd; dark = ndark;
    cv.dataset.kind = kind;
    grad.classList.toggle('on', kind === 'gradient');
    grad.style.animationDuration = (20 / speed).toFixed(1) + 's';
    cancelAnimationFrame(raf); raf = 0;
    resize();
    if (kind === 'none' || kind === 'gradient') { ctx.clearRect(0, 0, W, H); return; }
    if (reduce.matches) return;
    last = performance.now();
    raf = requestAnimationFrame(loop);
  }

  let rt = 0;
  window.addEventListener('resize', () => { clearTimeout(rt); rt = setTimeout(resize, 150); });
  window.addEventListener('pointermove', (e) => { mouse.x = e.clientX; mouse.y = e.clientY; }, { passive: true });
  window.addEventListener('pointerleave', () => { mouse.x = mouse.y = -9999; });
  window.FX = { set, tint };
})();
