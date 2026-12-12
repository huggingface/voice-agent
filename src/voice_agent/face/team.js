const $ = selector => document.querySelector(selector)
const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition
const synth = window.speechSynthesis
const talk = $('.talk')
const input = $('input')
const notice = $('#notice')
const voices = new Map()
const drafts = new Map()
let members = [], selected = 'Ari', muted = false, recognition, sequence = 0, applied = 0

function element(tag, className, text = '') {
  const el = document.createElement(tag)
  el.className = className
  el.textContent = text
  return el
}

const agent = name => members.find(m => m.name === name)
const index = m => members.indexOf(m)
function portrait(m) {
  const {map, pal} = Object.values(CHARS)[index(m) % Object.keys(CHARS).length]
  const canvas = document.createElement('canvas')
  canvas.width = map[0].length * 3
  canvas.height = map.length * 3
  const ctx = canvas.getContext('2d')
  map.forEach((row, y) => [...row].forEach((pixel, x) => {
    if (pal[pixel]) {
      ctx.fillStyle = pal[pixel]
      ctx.fillRect(x * 3, y * 3, 3, 3)
    }
  }))
  const box = element('div', 'avatar')
  box.append(canvas)
  return box
}

function tree() {
  const root = $('#tree')
  const positions = new Map()
  let leaves = 0, depth = 0
  function layout(m, level) {
    depth = Math.max(level, depth)
    const xs = members.filter(c => c.parent === m.name).map(c => layout(c, level + 1))
    const x = xs.length ? (xs[0] + xs.at(-1)) / 2 : 132 + 264 * leaves++
    positions.set(m.name, {x, y: 24 + 228 * level})
    return x
  }
  layout(agent('Ari'), 0)
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg')
  svg.setAttribute('width', leaves * 264)
  svg.setAttribute('height', (depth + 1) * 228)
  root.style.width = leaves * 264 + 'px'
  root.style.height = (depth + 1) * 228 + 'px'
  root.replaceChildren(svg)
  const ancestors = new Set()
  for (let a = agent(selected); a; a = agent(a.parent)) ancestors.add(a.name)
  for (const m of members) {
    const {x, y} = positions.get(m.name)
    if (m.parent) {
      const p = positions.get(m.parent)
      const line = document.createElementNS(svg.namespaceURI, 'path')
      line.setAttribute('d', 'M' + p.x + ' ' + (y - 62) + 'v31H' + x + 'v31')
      line.setAttribute('fill', 'none')
      line.setAttribute('stroke-width', 2)
      const highlight = ancestors.has(m.name)
      line.setAttribute('stroke', highlight ? '#ffda59' : '#646b7e')
      if (highlight) svg.append(line)
      else svg.prepend(line)
    }
    const active = selected === m.name
    const card = element('button', active ? 'card selected' : 'card')
    card.setAttribute('aria-pressed', active)
    card.style.left = x - 105 + 'px'
    card.style.top = y + 'px'
    card.append(portrait(m), element('b', '', m.name), element('small', '', m.role),
      element('small', 'model', m.model))
    if (active) card.append(element('span', 'tag', 'Talking to ' + m.name))
    if (m.busy || m.history.at(-1)?.sender === 'Error')
      card.append(element('span', 'state', m.busy ? 'Working' : 'Error'))
    card.onclick = () => switchTo(m)
    root.append(card)
  }
}

function switchTo(m) {
  drafts.set(selected, input.value)
  recognition?.abort()
  recognition = null
  synth?.cancel()
  selected = m.name
  input.value = drafts.get(selected) || ''
  notice.textContent = ''
  render()
  $('.selected').scrollIntoView({block:'nearest', inline:'nearest'})
}

function available() {
  const all = synth?.getVoices() || []
  const english = all.filter(v => v.lang.startsWith('en'))
  return english.length ? english : all
}
function voiceFor(m) {
  const choices = available()
  return choices.find(v => v.voiceURI === voices.get(m.name)) || choices[index(m) % choices.length]
}
function voiceMenu() {
  if (!members.length) return
  const menu = $('#voice')
  menu.replaceChildren(...available().map(v => new Option(v.name, v.voiceURI)))
  if (!menu.length) menu.add(new Option(synth ? 'Default voice' : 'Text only', ''))
  menu.value = voiceFor(agent(selected))?.voiceURI || ''
}
synth?.addEventListener('voiceschanged', voiceMenu)
$('#voice').onchange = e => voices.set(selected, e.target.value)
$('#mute').onclick = e => {
  muted = !muted
  synth?.cancel()
  e.target.textContent = muted ? 'Unmute' : 'Mute'
}
function speak(m, text) {
  if (muted || !synth || recognition) return
  synth.cancel()
  const utterance = new SpeechSynthesisUtterance(text)
  utterance.voice = voiceFor(m) || null
  utterance.pitch = 1 + ((index(m) % 5) - 2) * 0.1
  synth.speak(utterance)
}

function controls() {
  talk.disabled = !Recognition || !members.length
  talk.classList.toggle('live', !!recognition)
  talk.textContent = !Recognition ? 'Voice input unavailable · type below' :
    recognition ? '■  Finish speaking' : 'Talk to ' + selected
}

function render() {
  const m = agent(selected)
  $('.count').textContent = members.length + (members.length === 1 ? ' agent' : ' agents')
  tree()
  $('#portrait').replaceChildren(portrait(m))
  $('h2').textContent = selected
  $('#role').textContent = m.role
  $('#model').value = m.model
  $('#model').disabled = m.busy
  input.placeholder = 'Message ' + selected + '…'
  $('footer').textContent = members.length === 1 ? 'Tell Ari who should join your team.' :
    'Pick a card or say “Talk to ' + members.at(-1).name + '” to switch.'
  const chat = $('#chat')
  chat.replaceChildren()
  if (!m.history.length) chat.append(element('div', 'msg', members.length === 1 ?
    'Try saying “Create two developers on Astra 6.3 and a reviewer on Opus 5.5. Put a tester under the reviewer.”' :
    'Ask ' + selected + ' about the project.'))
  for (const {sender, text} of m.history) {
    const me = sender === 'You'
    chat.append(element('div', me ? 'label you' : 'label', sender),
      element('div', me ? 'msg me' : sender === 'Error' ? 'msg error' : 'msg', text))
  }
  chat.scrollTop = chat.scrollHeight
  voiceMenu()
  controls()
}

async function sync(data) {
  const id = ++sequence
  try {
    const response = await fetch('/team', {
      method: data ? 'POST' : 'GET',
      headers: {'X-Team': $('meta[name=team]').content, 'Content-Type':'application/json'},
      body: JSON.stringify(data)
    })
    if (!response.ok) throw Error(await response.text())
    const state = await response.json()
    if (id < applied) return
    applied = id
    $('#connection').textContent = '● Connected'
    if (JSON.stringify(members) === JSON.stringify(state.members)) return
    const previous = agent(selected)
    if (!members.length) $('#model').replaceChildren(...state.models.map(n => new Option(n, n)))
    const changedTree = members.length !== state.members.length || members.some((m,i) => m.parent !== state.members[i]?.parent)
    members = state.members
    const current = agent(selected)
    const last = current.history.at(-1)
    if (previous && last?.sender === selected && current.history.length > previous.history.length)
      speak(current, last.text)
    render()
    if (changedTree) $('.selected').scrollIntoView({block:'nearest', inline:'nearest'})
  } catch (error) {
    if (!data) $('#connection').textContent = 'Disconnected'
    notice.textContent = error.message
    if (data?.text && selected === data.name && !input.value) input.value = data.text
    if (members.length) $('#model').value = agent(selected).model
  }
}
$('#model').onchange = e => sync({name:selected, model:e.target.value})

function send(text) {
  text = text.trim()
  if (!text) return
  synth?.cancel()
  notice.textContent = ''
  input.value = ''
  const command = text.replace(/[.!?]+$/, '').replace(/six point three/ig, '6.3')
    .replace(/five point five/ig, '5.5')
  const target = command.match(/^(?:talk to|switch to|speak to) (.+)$/i)
  if (target) {
    const matches = members.filter(m => [m.name, m.role].some(s =>
      s.toLowerCase() === target[1].replace(/^the /i, '').toLowerCase()))
    if (matches.length === 1) switchTo(matches[0])
    else notice.textContent = 'Say the agent’s name or pick a card.'
    return
  }
  const model = command.match(/^(?:set (\w+) to |use )?(astra 6\.3|opus 5\.5)(?: for (\w+))?$/i)
  if (model) {
    const name = (model[1] || model[3] || selected).toLowerCase()
    const m = members.find(a => a.name.toLowerCase() === name)
    if (m) sync({name:m.name, model:/astra/i.test(model[2]) ? 'Astra 6.3' : 'Opus 5.5'})
    else notice.textContent = 'Unknown agent: ' + name
    return
  }
  sync({name:selected, text})
}
$('form').onsubmit = e => { e.preventDefault(); send(input.value) }
talk.onclick = () => {
  if (recognition) return recognition.stop()
  synth?.cancel()
  const mic = recognition = new Recognition()
  mic.lang = 'en-US'
  notice.textContent = 'Listening…'
  controls()
  mic.onresult = e => {
    if (mic === recognition) send(e.results[0][0].transcript)
  }
  mic.onerror = e => {
    if (mic === recognition) notice.textContent = 'Microphone: ' + e.error + '. Try typing below.'
  }
  mic.onend = () => {
    if (mic !== recognition) return
    recognition = null
    if (notice.textContent === 'Listening…') notice.textContent = ''
    controls()
  }
  try { mic.start() } catch (error) {
    recognition = null
    controls()
    notice.textContent = error.message
  }
}
window.addEventListener('resize', () => {
  $('.selected')?.scrollIntoView({block:'nearest', inline:'nearest'})
  $('#chat').scrollTop = $('#chat').scrollHeight
})
async function poll() {
  await sync()
  setTimeout(poll, 650)
}
poll()
