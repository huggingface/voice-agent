// Pixel-art celebration, in the style of the voice agent's mascots: a party popper in the middle of the
// main screen pops, confetti bursts out and flutters down, fireworks go off, in hard steps, then fades out.
// Usage: osascript -l JavaScript celebrate.js [message]
ObjC.import('Cocoa');

const PAL = {
  k: [0, 0, 0, 255], w: [255, 255, 255, 255], g: [0xc8, 0xcc, 0xd2, 255],
  y: [0xff, 0xd2, 0x1e, 255], o: [0xff, 0x9d, 0x0b, 255], l: [0xff, 0xf6, 0xb0, 255],
  r: [0xff, 0x4d, 0x4d, 255], p: [0xff, 0x6f, 0xb5, 255], c: [0x3e, 0xc7, 0xff, 255],
  n: [0x4c, 0xd9, 0x64, 255], v: [0x9b, 0x6b, 0xff, 255],
  s: [0, 0, 0, 0.2 * 255],  // hard drop shadow
};
const CONFETTI = ['r', 'p', 'c', 'n', 'v', 'y', 'o'];
const colorCache = {};
function color(key) {
  if (!colorCache[key]) {
    const [r, g, b, a] = PAL[key];
    colorCache[key] = $.NSColor.colorWithSRGBRedGreenBlueAlpha(r / 255, g / 255, b / 255, a / 255);
  }
  return colorCache[key];
}

// 5-row pixel font (uppercase), close to the face's Silkscreen.
const FONT = {
  A: ['.##.', '#..#', '####', '#..#', '#..#'], B: ['###.', '#..#', '###.', '#..#', '###.'],
  C: ['.###', '#...', '#...', '#...', '.###'], D: ['###.', '#..#', '#..#', '#..#', '###.'],
  E: ['####', '#...', '###.', '#...', '####'], F: ['####', '#...', '###.', '#...', '#...'],
  G: ['.###', '#...', '#.##', '#..#', '.###'], H: ['#..#', '#..#', '####', '#..#', '#..#'],
  I: ['###', '.#.', '.#.', '.#.', '###'], J: ['..##', '...#', '...#', '#..#', '.##.'],
  K: ['#..#', '#.#.', '##..', '#.#.', '#..#'], L: ['#...', '#...', '#...', '#...', '####'],
  M: ['#...#', '##.##', '#.#.#', '#...#', '#...#'], N: ['#..#', '##.#', '#.##', '#..#', '#..#'],
  O: ['.##.', '#..#', '#..#', '#..#', '.##.'], P: ['###.', '#..#', '###.', '#...', '#...'],
  Q: ['.##.', '#..#', '#..#', '#.#.', '.#.#'], R: ['###.', '#..#', '###.', '#.#.', '#..#'],
  S: ['.###', '#...', '.##.', '...#', '###.'], T: ['###', '.#.', '.#.', '.#.', '.#.'],
  U: ['#..#', '#..#', '#..#', '#..#', '.##.'], V: ['#...#', '#...#', '#...#', '.#.#.', '..#..'],
  W: ['#...#', '#...#', '#.#.#', '##.##', '#...#'], X: ['#...#', '.#.#.', '..#..', '.#.#.', '#...#'],
  Y: ['#...#', '.#.#.', '..#..', '..#..', '..#..'], Z: ['####', '...#', '.##.', '#...', '####'],
  0: ['.##.', '#.##', '##.#', '#..#', '.##.'], 1: ['.#.', '##.', '.#.', '.#.', '###'],
  2: ['###.', '...#', '.##.', '#...', '####'], 3: ['###.', '...#', '.##.', '...#', '###.'],
  4: ['#..#', '#..#', '####', '...#', '...#'], 5: ['####', '#...', '###.', '...#', '###.'],
  6: ['.##.', '#...', '###.', '#..#', '.##.'], 7: ['####', '...#', '..#.', '.#..', '.#..'],
  8: ['.##.', '#..#', '.##.', '#..#', '.##.'], 9: ['.##.', '#..#', '.###', '...#', '.##.'],
  '!': ['#', '#', '#', '.', '#'], '?': ['###.', '...#', '.##.', '....', '.#..'],
  '.': ['.', '.', '.', '.', '#'], ',': ['.', '.', '.', '#', '#'], "'": ['#', '#', '.', '.', '.'],
  '"': ['#.#', '#.#', '...', '...', '...'], '-': ['...', '...', '###', '...', '...'],
  ':': ['.', '#', '.', '#', '.'], ';': ['.', '#', '.', '#', '#'], '/': ['...#', '..#.', '.#..', '.#..', '#...'],
  '+': ['...', '.#.', '###', '.#.', '...'], '(': ['.#', '#.', '#.', '#.', '.#'], ')': ['#.', '.#', '.#', '.#', '#.'],
  '&': ['.#..', '#.#.', '.#.#', '#.#.', '.#.#'], '#': ['.#.#.', '#####', '.#.#.', '#####', '.#.#.'],
  '%': ['#..#', '..#.', '.#..', '#...', '#..#'], '…': ['.....', '.....', '.....', '.....', '#.#.#'],
  ' ': ['..', '..', '..', '..', '..'],
};
function glyph(ch) { return FONT[ch] || FONT['?']; }
function textWidth(s) { return [...s].reduce((w, ch) => w + glyph(ch)[0].length + 1, 0) - 1; }
function normalize(s) { return s.normalize('NFD').replace(/[̀-ͯ]/g, '').toUpperCase(); }
function wrap(text, maxCols) {
  const lines = []; let line = '';
  for (const word of text.split(' ')) {
    const next = line ? line + ' ' + word : word;
    if (textWidth(next) <= maxCols || !line) line = next; else { lines.push(line); line = word; }
  }
  if (line) lines.push(line);
  return lines.slice(0, 3);
}

// --- drawing --------------------------------------------------------------------------------------
// cells: Map "x,y" -> palette key. Runs of one colour in a row become one rect.
function paint(cells, gw, gh, cell) {
  const img = $.NSImage.alloc.initWithSize($.NSMakeSize(gw * cell, gh * cell));
  img.lockFocus;
  const pass = offset => {
    for (let y = 0; y < gh; y++) {
      let x = 0;
      while (x < gw) {
        const key = cells.get(x + ',' + y);
        if (!key) { x++; continue; }
        let x2 = x + 1;
        while (x2 < gw && cells.get(x2 + ',' + y) === key) x2++;
        color(offset ? 's' : key).setFill;
        $.NSBezierPath.fillRect($.NSMakeRect(x * cell + offset, (gh - 1 - y) * cell - offset, (x2 - x) * cell, cell));
        x = x2;
      }
    }
  };
  pass(Math.max(2, Math.round(cell * 0.6)));
  pass(0);
  img.unlockFocus;
  return img;
}
function put(cells, x, y, key) {
  x = Math.round(x); y = Math.round(y);
  if (x >= 0 && y >= 0 && x < GW && y < GH) cells.set(x + ',' + y, key);
}

// Deterministic-per-run random numbers (a fresh seed each run, so every party looks a bit different).
let seed = (Date.now() & 0x7fffffff) || 1;
function rnd() { seed = (seed * 48271) % 0x7fffffff; return seed / 0x7fffffff; }

const GW = 84, GH = 60, CX = 42, BASE = 58;   // popper tip sits at (CX, BASE)
const POP_H = 13;                             // popper height in pixels
const MOUTH = BASE - POP_H + 1;               // y of the rim

// Party popper: a striped cone with its mouth up. kick > 0 squashes it for the "pop".
function popper(cells, kick) {
  const top = MOUTH + kick;
  for (let i = 0; i < BASE - top + 1; i++) {
    const y = top + i, hw = Math.max(1, Math.round(7 - i * 6 / (BASE - top)));
    for (let x = CX - hw; x < CX + hw; x++) {
      const edge = x === CX - hw || x === CX + hw - 1 || y === BASE;
      put(cells, x, y, edge ? 'k' : i === 0 ? 'l' : ((x + y) & 3) < 2 ? 'p' : 'y');
    }
  }
  for (let x = CX - 8; x < CX + 8; x++) { put(cells, x, top - 1, 'k'); }   // rim
  put(cells, CX - 8, top, 'k'); put(cells, CX + 7, top, 'k');
}

// Confetti: launched from the mouth, slowed by drag, pulled down by gravity, fluttering between shapes.
function makeConfetti(n) {
  const parts = [];
  for (let i = 0; i < n; i++) {
    const a = (-90 + (rnd() - 0.5) * 150) * Math.PI / 180, sp = 2.6 + rnd() * 3.4;
    parts.push({ x: CX - 0.5 + (rnd() - 0.5) * 6, y: MOUTH - 2, vx: Math.cos(a) * sp, vy: Math.sin(a) * sp,
                 col: CONFETTI[Math.floor(rnd() * CONFETTI.length)], ph: Math.floor(rnd() * 4),
                 born: Math.floor(rnd() * 4) + 2 });
  }
  return parts;
}
function drawConfetti(cells, parts, f) {
  for (const p of parts) {
    if (f < p.born) continue;
    const t = (f + p.ph) & 3, x = p.x, y = p.y;
    put(cells, x, y, p.col);
    if (t === 0 || t === 1) put(cells, x + 1, y, p.col);      // flat
    else if (t === 2) put(cells, x, y + 1, p.col);            // edge-on
  }
}
function stepConfetti(parts, f) {
  for (const p of parts) {
    if (f < p.born) continue;
    p.x += p.vx; p.y += p.vy;
    p.vx *= 0.92; p.vy = p.vy * 0.9 + 0.22;
    if (p.vy > 0.9) { p.vy = 0.9; p.x += (((f + p.ph) & 3) < 2 ? 0.4 : -0.4); }  // flutter down
  }
}

// Fireworks: a ring of rays that expands, turns into sparkles, then blinks out.
function drawFirework(cells, fw, f) {
  const a = f - fw.at;
  if (a < 0 || a > 10) return;
  if (a < 2) {            // rocket trail going up
    for (let i = 0; i < 3; i++) put(cells, fw.x, fw.y + 8 - a * 4 + i, i ? 'o' : 'l');
    return;
  }
  const r = a - 2, rays = 10;
  for (let k = 0; k < rays; k++) {
    const ang = (k / rays) * 2 * Math.PI + fw.spin;
    const cos = Math.cos(ang), sin = Math.sin(ang);
    if (r < 5) {
      for (let d = Math.max(1, r - 1); d <= r + 1; d++)
        put(cells, fw.x + cos * d * 1.8, fw.y + sin * d * 1.8, d === r + 1 ? 'l' : fw.col);
    } else if ((a + k) & 1) {
      put(cells, fw.x + cos * (r + 1) * 1.8, fw.y + sin * (r + 1) * 1.8 + (r - 5), r > 6 ? 'o' : fw.col);
    }
  }
  if (r < 2) put(cells, fw.x, fw.y, 'w');
}

const FRAMES = 44;
function makeFrames(C) {
  const parts = makeConfetti(90);
  const fws = [
    { x: 16 + rnd() * 6, y: 12 + rnd() * 4, at: 4, col: 'c' },
    { x: GW - 22 + rnd() * 6, y: 10 + rnd() * 4, at: 9, col: 'p' },
    { x: 30 + rnd() * 24, y: 6 + rnd() * 3, at: 15, col: 'n' },
    { x: 12 + rnd() * 10, y: 20 + rnd() * 5, at: 21, col: 'y' },
    { x: GW - 20 + rnd() * 8, y: 18 + rnd() * 5, at: 26, col: 'v' },
  ].map(fw => Object.assign(fw, { x: Math.round(fw.x), y: Math.round(fw.y), spin: rnd() }));
  const frames = [];
  for (let f = 0; f < FRAMES; f++) {
    const cells = new Map();
    fws.forEach(fw => drawFirework(cells, fw, f));
    drawConfetti(cells, parts, f);
    popper(cells, f === 1 ? 2 : f === 2 ? 1 : 0);
    if (f >= 2 && f <= 4) {   // "pop" lines around the mouth
      const r = 9 + (f - 2) * 2;
      for (const deg of [-160, -130, -50, -20]) {
        const ang = deg * Math.PI / 180;
        for (let d = r; d < r + 2; d++) put(cells, CX - 0.5 + Math.cos(ang) * d, MOUTH + Math.sin(ang) * d, 'y');
      }
    }
    frames.push(paint(cells, GW, GH, C));
    stepConfetti(parts, f);
  }
  return frames;
}

// The message bubble, styled like the face's .bub: white, 3 px black border, hard 5 px shadow, black tab.
function bubble(lines, scale, tab) {
  const T = 3, pad = 12, tabH = 18;
  const gap = 6, lineH = 5 * scale, textW = Math.max(...lines.map(textWidth)) * scale;
  const bw = textW + 2 * (pad + T), bh = lines.length * lineH + (lines.length - 1) * gap + 2 * (pad + T);
  const tabW = textWidth(tab) * 2 + 16;
  const W = Math.max(bw, tabW) + 5, H = bh + tabH + 5;
  const img = $.NSImage.alloc.initWithSize($.NSMakeSize(W, H));
  img.lockFocus;
  const fill = (key, x, yTop, w, h) => { color(key).setFill; $.NSBezierPath.fillRect($.NSMakeRect(x, H - yTop - h, w, h)); };
  const text = (s, x, yTop, px, key) => {
    let cx = x, i = 0;
    for (const ch of s) {
      const gl = glyph(ch), k = typeof key === 'function' ? key(i++) : key;
      gl.forEach((row, gy) => [...row].forEach((c, gx) => { if (c === '#') fill(k, cx + gx * px, yTop + gy * px, px, px); }));
      cx += (gl[0].length + 1) * px;
    }
  };
  fill('k', 5, tabH + 5, bw, bh);                       // hard shadow
  fill('k', 0, tabH, bw, bh); fill('w', T, tabH + T, bw - 2 * T, bh - 2 * T);
  fill('k', 0, 0, tabW, tabH + T);                      // the tab, joined to the border
  text(tab, 8, 4, 2, i => ['y', 'p', 'c', 'n'][i % 4]);
  lines.forEach((ln, i) => text(ln, T + pad, tabH + T + pad + i * (lineH + gap), scale, 'k'));
  img.unlockFocus;
  return img;
}

function run(argv) {
  const message = normalize(((argv && argv[0]) ? String(argv[0]) : '').replace(/\s+/g, ' ').trim());
  const app = $.NSApplication.sharedApplication;
  app.setActivationPolicy($.NSApplicationActivationPolicyAccessory);

  const C = 7;                                        // screen points per pixel
  const frames = makeFrames(C);
  const lines = message ? wrap(message, 26 * 6) : [];
  const bub = lines.length ? bubble(lines, 3, 'YAY!') : null;
  const bubSize = bub ? bub.size : { width: 0, height: 0 };

  const FW = GW * C, FH = GH * C, W = Math.max(FW, bubSize.width), H = FH + (bub ? bubSize.height + 10 : 0);
  const screen = $.NSScreen.mainScreen.frame;
  const rect = $.NSMakeRect(Math.round(screen.origin.x + (screen.size.width - W) / 2),
                            Math.round(screen.origin.y + (screen.size.height - H) / 2), W, H);
  const win = $.NSWindow.alloc.initWithContentRectStyleMaskBackingDefer(
    rect, $.NSWindowStyleMaskBorderless, $.NSBackingStoreBuffered, false);
  win.opaque = false;
  win.backgroundColor = $.NSColor.clearColor;
  win.hasShadow = false;
  win.ignoresMouseEvents = true;
  win.level = $.CGShieldingWindowLevel();
  win.collectionBehavior = $.NSWindowCollectionBehaviorCanJoinAllSpaces |
    $.NSWindowCollectionBehaviorStationary | $.NSWindowCollectionBehaviorFullScreenAuxiliary;
  win.releasedWhenClosed = false;

  const view = $.NSImageView.alloc.initWithFrame($.NSMakeRect(Math.round((W - FW) / 2), H - FH, FW, FH));
  view.imageScaling = $.NSImageScaleNone;
  view.image = frames[0];
  win.contentView.addSubview(view);
  let bv = null;
  if (bub) {
    bv = $.NSImageView.alloc.initWithFrame($.NSMakeRect(Math.round((W - bubSize.width) / 2), 0, bubSize.width, bubSize.height));
    bv.imageScaling = $.NSImageScaleNone;
    bv.image = bub;
    bv.hidden = true;
    win.contentView.addSubview(bv);
  }

  const step = ms => $.NSRunLoop.currentRunLoop.runUntilDate($.NSDate.dateWithTimeIntervalSinceNow(ms / 1000));
  const show = (f, alpha) => { view.image = frames[f]; win.alphaValue = alpha; win.display; };

  // Stepped like the face's animations: the pop, the confetti and fireworks, then a stepped fade-out.
  win.orderFrontRegardless;
  for (let f = 0; f < FRAMES; f++) {
    if (bv && f === 3) bv.hidden = false;             // the bubble pops in with the confetti
    show(f, 1); step(f < 3 ? 110 : 70);
  }
  step(250);
  for (const a of [0.66, 0.33]) { show(FRAMES - 1, a); step(110); }
  win.orderOut(null);
  win.close;
}
