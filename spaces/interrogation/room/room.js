'use strict';
// Interrogation room: draws the scene, plays the suspect's voice and streams the
// detective's microphone to /ws. The message fields are in docs/interrogation-backend.md.

const W = 92, H = 52, C = 14;          // scene grid: 92x52 cells of 14 px
const RATE = 24000;                     // PCM16 mono, both directions
const SEND_SAMPLES = 2400;              // 100 ms per audio message (the backend allows 2 s)
const ROUND_SECONDS = 900;              // create_app(max_seconds=...) default
const FRAME_MS = 140;
const TALK = ['idle', 'talk-1', 'talk-2', 'talk-1'];
const ART = {'lark-01': 'ren-calder'};  // case id -> sprite prefix in art/
const SLIPS = ['print', 'note', 'receipt'];

const $ = id => document.getElementById(id);
const scene = $('scene');

// ---- drawing -------------------------------------------------------------
function draw(svg, cells, w = W, h = H) {
  svg.setAttribute('viewBox', `0 0 ${w} ${h}`);
  svg.setAttribute('width', w * C);
  svg.setAttribute('height', h * C);
  svg.setAttribute('shape-rendering', 'crispEdges');
  svg.innerHTML = cells.map(([x, y, cw, ch, fill]) =>
    `<rect x="${x}" y="${y}" width="${cw}" height="${ch}" fill="${fill}"/>`).join('');
}

function back() {
  const c = [[0, 0, W, 34, '#2b2a40'], [0, 0, W, 2, '#222136']];
  for (let r = 8; r < 34; r++) {            // stepped light cone under the lamp
    const half = 3 + ((r - 8) >> 1);
    c.push([46 - half, r, 2 * half + 1, 1, '#36354f']);
  }
  c.push([0, 34, W, 18, '#1c1b28'], [0, 33, W, 1, '#222136'],
    // one-way mirror
    [4, 7, 19, 18, '#4a4866'], [5, 8, 17, 16, '#12111c'], [7, 9, 1, 7, '#1f1e2e'], [9, 9, 1, 3, '#1f1e2e'],
    // clock at nine
    [27, 7, 5, 5, '#e9dcb8'], [29, 8, 1, 2, '#0b0a12'], [27, 9, 3, 1, '#0b0a12'],
    // door
    [72, 9, 13, 25, '#3a3952'], [73, 10, 11, 24, '#323148'], [76, 13, 5, 5, '#12111c'], [78, 13, 1, 5, '#3a3952'],
    [82, 22, 1, 2, '#8c86a6'],
    // lamp
    [46, 0, 1, 4, '#0b0a12'], [43, 4, 7, 2, '#4a4866'], [45, 6, 3, 1, '#ffe9a8']);
  return c;
}

function front(listening) {
  return [[0, 40, W, 2, '#8b5e3c'], [0, 42, W, 10, '#6b4630'], [0, 42, W, 1, '#4f3322'],
    // tape recorder: the microphone; its light is on while listening
    [9, 42, 10, 5, '#00000055'], [8, 41, 10, 5, '#1d1c28'], [9, 42, 3, 3, '#4a4866'], [13, 42, 3, 3, '#4a4866'],
    [16, 41, 1, 1, listening ? '#c8323a' : '#4a4866']];
}

function folder(won) {
  return [[1, 2, 11, 6, '#00000055'], [0, 1, 11, 6, '#c9b88c'], [0, 0, 4, 1, '#c9b88c'], [1, 1, 9, 1, '#e9dcb8'],
    [2, 3, 3, 2, '#6a6380'], [6, 3, 3, 1, '#a8996f'], [6, 5, 3, 1, '#a8996f'], [0, 6, 11, 1, won ? '#c8323a' : '#a8996f']];
}

// Sweat drops beside the temples, in the 32x32 sprite's own pixels.
const DROPS = [[7, 11], [24, 11], [23, 15]];
function drops(stress) {
  return DROPS.slice(0, stress).flatMap(([x, y]) => [[x, y, 1, 1, '#e8f7ff'], [x, y + 1, 1, 1, '#9fd8ff']]);
}

function fit() {
  const s = Math.min(innerWidth / 1280, innerHeight / 720);
  scene.style.transform = `scale(${s})`;
}

// ---- state ---------------------------------------------------------------
let ws = null, ctx = null, ready = false, paused = false, micOn = false;
let caseInfo = null, art = 'ren-calder', game = {won: false, stress: 0};
let started = 0, wonAt = 0;
const replies = new Map();   // response_id -> {text, heard, row}
let current = '';

function setGame(g) {
  const first = g.won && !game.won;
  game = {won: !!g.won, stress: Math.max(0, Math.min(3, g.stress | 0))};
  document.querySelectorAll('#meter i').forEach((i, n) => i.classList.toggle('on', n < game.stress));
  scene.classList.remove('s0', 's1', 's2', 's3');
  scene.classList.add('s' + game.stress);
  scene.classList.toggle('won', game.won);
  draw($('drops'), drops(game.stress), 32, 32);
  draw($('folderArt'), folder(game.won), 12, 8);
  if (first) wonAt = started ? (performance.now() - started) / 1000 : 0;
  tick();
}

function clock(sec) {
  sec = Math.max(0, Math.round(sec));
  return `${String(Math.floor(sec / 60)).padStart(2, '0')}:${String(sec % 60).padStart(2, '0')}`;
}

function tick() {
  const t = $('timer');
  if (game.won) t.textContent = 'CASE CLOSED - ' + clock(wonAt);
  else if (started) t.textContent = clock(ROUND_SECONDS - (performance.now() - started) / 1000);
}

// ---- conversation --------------------------------------------------------
function row(cls, who) {
  const d = document.createElement('div');
  if (cls) d.className = cls;
  const s = document.createElement('span');
  s.textContent = who;
  d.append(s, document.createElement('em'));
  $('log').append(d);
  $('log').scrollTop = $('log').scrollHeight;
  return d.lastChild;
}

function paint(el, r) {
  el.textContent = '';
  if (r.heard === null) { el.textContent = r.text; return; }
  // After an interruption: keep what was actually heard, cross out the rest.
  const heard = r.heard.trim();
  el.append(heard);
  if (heard && r.text.startsWith(heard) && r.text.length > heard.length) {
    const s = document.createElement('s');
    s.textContent = r.text.slice(heard.length);
    el.append(s);
  }
}

function reply(id) {
  if (!replies.has(id)) replies.set(id, {text: '', heard: null, row: row('', caseInfo ? first() : 'SUSPECT')});
  return replies.get(id);
}

function first() { return caseInfo.suspect.name.split(' ')[0].toUpperCase(); }

function show(id) {
  const r = replies.get(id);
  if (!r) return;
  current = id;
  $('bubble').hidden = false;
  paint($('said'), r);
}

let youTimer = 0;
function heard(text) {
  row('y', 'YOU').textContent = text;
  const y = $('you');
  y.textContent = text;
  y.hidden = false;
  clearTimeout(youTimer);
  youTimer = setTimeout(() => { y.hidden = true; }, 6000);
}

// ---- voice out -----------------------------------------------------------
let playHead = 0, chunks = [];
const sources = new Set();

function int16(b64) {
  const bin = atob(b64), bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  return new Int16Array(bytes.buffer, 0, bytes.length >> 1);
}

function play(m) {
  if (!ctx) return;
  const pcm = int16(m.audio);
  if (!pcm.length) return;
  const buf = ctx.createBuffer(1, pcm.length, RATE), ch = buf.getChannelData(0);
  for (let i = 0; i < pcm.length; i++) ch[i] = pcm[i] / 32768;
  const src = ctx.createBufferSource();
  src.buffer = buf;
  src.connect(ctx.destination);
  const t0 = Math.max(ctx.currentTime + 0.05, playHead);
  src.start(t0);
  playHead = t0 + buf.duration;
  sources.add(src);
  src.onended = () => sources.delete(src);
  const ci = m.content_index | 0;
  const before = chunks.filter(c => c.item === m.item_id && c.ci === ci).reduce((a, c) => a + c.dur, 0);
  chunks.push({item: m.item_id, ci, t0, dur: buf.duration, before});
  const now = ctx.currentTime;
  chunks = chunks.filter(c => c.t0 + c.dur > now - 60);
}

// The detective spoke over Ren: stop his audio and tell the server what was really played.
function bargeIn() {
  if (!ctx) return;
  const now = ctx.currentTime, cut = new Map();
  for (const c of chunks) {
    const key = c.item + '\n' + c.ci;
    const played = now >= c.t0 + c.dur ? c.before + c.dur : now > c.t0 ? c.before + (now - c.t0) : c.before;
    const e = cut.get(key) || {item: c.item, ci: c.ci, played: 0, pending: false};
    e.played = Math.max(e.played, played);
    e.pending = e.pending || c.t0 + c.dur > now;
    cut.set(key, e);
  }
  for (const s of sources) { try { s.stop(); } catch (e) { /* already stopped */ } }
  sources.clear();
  chunks = [];
  playHead = 0;
  for (const e of cut.values()) {
    if (e.pending) send({type: 'truncate', item_id: e.item, content_index: e.ci, audio_end_ms: Math.floor(e.played * 1000)});
  }
}

function talking() { return !!ctx && ctx.currentTime < playHead; }

const frames = {};
let frame = -1;
function animate() {
  const want = talking() ? TALK[Math.floor(performance.now() / FRAME_MS) % TALK.length] : 'idle';
  if (want !== frame) { frame = want; $('sprite').src = frames[want].src; }
  requestAnimationFrame(animate);
}

// ---- voice in ------------------------------------------------------------
const TAP = `class Tap extends AudioWorkletProcessor {
  process(inputs) { const ch = inputs[0] && inputs[0][0]; if (ch) this.port.postMessage(ch.slice(0)); return true; }
}
registerProcessor('tap', Tap);`;

// Linear resampling from the context rate to 24 kHz. `pos` is the read position in
// the current block; -1 is the previous block's last sample (`prev`).
let pos = 0, prev = 0, pending = [];
function collect(input) {
  const step = ctx.sampleRate / RATE, n = input.length;
  for (; pos < n - 1; pos += step) {
    const i = Math.floor(pos), f = pos - i;
    const a = i < 0 ? prev : input[i];
    const v = a + (input[i + 1] - a) * f;
    pending.push(Math.max(-1, Math.min(1, v)) * 32767);
  }
  pos -= n;
  prev = input[n - 1];
  while (pending.length >= SEND_SAMPLES) {
    const pcm = Int16Array.from(pending.splice(0, SEND_SAMPLES));
    if (ready && !paused) send({type: 'audio', audio: b64(pcm)});
  }
}

function b64(pcm) {
  const bytes = new Uint8Array(pcm.buffer);
  let s = '';
  for (let i = 0; i < bytes.length; i += 0x8000) s += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
  return btoa(s);
}

async function startMic() {
  try {
    const stream = await navigator.mediaDevices.getUserMedia(
      {audio: {channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true}});
    await ctx.audioWorklet.addModule(URL.createObjectURL(new Blob([TAP], {type: 'application/javascript'})));
    const tap = new AudioWorkletNode(ctx, 'tap');
    const mute = ctx.createGain();
    mute.gain.value = 0;                     // keeps the tap pulled without echoing the mic
    ctx.createMediaStreamSource(stream).connect(tap);
    tap.connect(mute).connect(ctx.destination);
    tap.port.onmessage = e => collect(e.data);
    micOn = true;
  } catch (err) {
    console.warn('microphone unavailable', err);
    micOn = false;
  }
  setMic();
}

function setMic() {
  const listening = micOn && !paused;
  scene.classList.toggle('paused', !listening);
  draw($('front'), front(listening));
  $('recl').lastChild.textContent = !micOn ? 'NO MICROPHONE - TYPE YOUR QUESTIONS'
    : paused ? 'PAUSED - CLICK THE TAPE TO LISTEN' : 'REC - CLICK THE TAPE TO PAUSE';
}

// ---- socket --------------------------------------------------------------
function send(m) {
  if (ws && ws.readyState === 1) ws.send(JSON.stringify(m));
}

function card(title, text, button) {
  scene.classList.remove('live');
  $('cardTitle').textContent = title;
  $('cardText').textContent = text;
  $('enter').textContent = button;
  $('enter').disabled = false;
}

function onMessage(m) {
  switch (m.type) {
    case 'status':
      if (m.state === 'connecting') $('cardText').textContent = 'Connecting to the suspect...';
      else if (m.state === 'ready') {
        ready = true;
        if (!started) started = performance.now();
        scene.classList.add('live');
      } else card(m.state === 'busy' ? 'ROOM OCCUPIED' : 'CONNECTION LOST', m.message || '', 'TRY AGAIN');
      break;
    case 'game': setGame(m); break;
    case 'said': {
      const r = reply(m.response_id || '');
      r.text += m.text;
      paint(r.row, r);
      show(m.response_id || '');
      break;
    }
    case 'assistant_heard': {
      const r = replies.get(m.response_id);
      if (!r) break;
      r.heard = m.text || '';
      paint(r.row, r);
      if (current === m.response_id) show(current);
      break;
    }
    case 'heard': heard(m.text); break;
    case 'audio': play(m); break;
    case 'barge_in': bargeIn(); break;
    case 'error': console.warn('room:', m.message); break;
  }
}

async function enter() {
  if (ws) { location.reload(); return; }     // each socket is a fresh game
  $('enter').disabled = true;
  $('cardText').textContent = 'Starting the microphone...';
  ctx = new AudioContext();
  await ctx.resume();
  await startMic();
  ws = new WebSocket(new URL('ws', location.href).href.replace(/^http/, 'ws'));
  ws.onmessage = e => { try { onMessage(JSON.parse(e.data)); } catch (err) { console.warn(err); } };
  ws.onclose = () => {
    ready = false;
    bargeIn();
    if (scene.classList.contains('live')) {
      card(game.won ? 'CASE CLOSED' : 'THE INTERVIEW IS OVER',
        game.won ? 'You got the confession.' : 'The suspect was taken back to holding.', 'START AGAIN');
    }
  };
}

// ---- case file -----------------------------------------------------------
function fillCase(c) {
  caseInfo = c;
  art = ART[c.id] || art;
  const [given, ...rest] = c.suspect.name.split(' ');
  const family = rest.join(' ') || given;
  $('cardTitle').textContent = c.title.toUpperCase();
  $('title').textContent = c.title.toUpperCase();
  $('tab').textContent = `${c.id.toUpperCase()} - ${family.toUpperCase()}, ${given[0]}.`;
  $('caseno').textContent = `CASE ${c.id.toUpperCase()} - OPEN`;
  $('brief').textContent = c.brief;
  $('backstory').textContent = c.suspect.backstory;
  $('mug').src = `static/art/${art}-idle.png`;
  $('mugname').textContent = `${c.suspect.name.toUpperCase()} - ${c.suspect.age}`;
  $('mugname').append(document.createElement('br'), c.suspect.role.toUpperCase());
  $('statement').textContent = `"${c.statement}"`;
  $('sig').textContent = `${given[0]}. ${family}`;
  $('who').textContent = c.suspect.name.toUpperCase();
  $('evidence').querySelector('.help').textContent = `Put a slip on the table and ${given} has to answer to it.`;
  c.evidence.forEach((e, n) => {
    const slip = document.createElement('div');
    slip.className = 'slip ' + SLIPS[n % SLIPS.length];
    slip.dataset.id = e.id;
    if (SLIPS[n % SLIPS.length] === 'note') slip.append(Object.assign(document.createElement('div'), {className: 'tape-strip'}));
    const h = document.createElement('h3');
    h.textContent = `${String(n + 1).padStart(2, '0')} - ${e.title.toUpperCase()}`;
    const b = document.createElement('button');
    b.className = 'btn';
    b.textContent = `SHOW ${given.toUpperCase()}`;
    b.onclick = () => showEvidence(e, slip);
    const ink = document.createElement('div');
    ink.className = 'ink';
    ink.textContent = 'SHOWN';
    slip.append(h, e.text, document.createElement('br'), b, ink);
    $('evidence').append(slip);
  });
  loadFrames();
}

function showEvidence(e, slip) {
  if (!ready) return;
  send({type: 'text', text: `I put the ${e.title.toLowerCase()} on the table in front of you. It says: "${e.text}"`});
  slip.classList.add('shown');
  closeFile();
}

function openFile() { scene.classList.add('show-file', 'opened'); }
function closeFile() { scene.classList.remove('show-file'); }

function loadFrames() {
  for (const f of new Set(TALK)) {
    frames[f] = new Image();
    frames[f].src = `static/art/${art}-${f}.png`;
  }
  frame = -1;
}

// ---- wiring --------------------------------------------------------------
draw($('back'), back());
draw($('front'), front(false));
setGame(game);
fit();
addEventListener('resize', fit);
$('folder').onclick = openFile;
$('close').onclick = closeFile;
$('dim').onclick = closeFile;
addEventListener('keydown', e => { if (e.key === 'Escape') closeFile(); });
$('logbtn').onclick = () => scene.classList.toggle('show-log');
$('tape').onclick = () => { if (micOn) { paused = !paused; setMic(); } };
$('enter').onclick = enter;
$('ask').onsubmit = e => {
  e.preventDefault();
  const text = $('q').value.trim();
  if (!text || !ready) return;
  send({type: 'text', text});
  $('q').value = '';
};
setInterval(tick, 250);
loadFrames();
requestAnimationFrame(animate);
fetch('api/case').then(r => r.json()).then(fillCase).catch(err => {
  console.warn(err);
  $('cardText').textContent = 'The case file could not be loaded. Reload the page to try again.';
});
