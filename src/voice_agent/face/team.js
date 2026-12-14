const $ = selector => document.querySelector(selector)
const talk = $('.talk')
const input = $('input')
const notice = $('#notice')
const voices = new Map()
const drafts = new Map()
const token = $('meta[name=team]').content
let inspected = null, lastOutput = null, online = false, pendingTerminal = null
let members = [], selected = 'Ari', muted = false, socket, speakers = [], sequence = 0, applied = 0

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
    card.setAttribute('aria-pressed', inspected === m.name)
    card.title = 'View ' + m.name + '’s terminal'
    if (inspected === m.name) {
      card.classList.add('inspecting')
      if (!active) card.append(element('span', 'tag inspect', 'Viewing terminal'))
    }
    card.style.left = x - 105 + 'px'
    card.style.top = y + 'px'
    card.append(portrait(m), element('b', '', m.name), element('small', '', m.role),
      element('small', 'model', m.model))
    if (active) card.append(element('span', 'tag', 'Talking to ' + m.name))
    if (m.busy || m.history.at(-1)?.sender === 'Error')
      card.append(element('span', 'state', m.busy ? 'Working' : 'Error'))
    card.onclick = () => inspect(m.name)
    root.append(card)
  }
}

function terminalHeader() {
  if (!inspected) return
  const m = agent(inspected)
  $('#terminalName').textContent = '›_  ' + inspected + '’s terminal'
  $('#activity').textContent = m.busy ? '● Working' : 'Idle'
  $('#handoff').textContent = 'Talk to ' + inspected
  $('#handoff').hidden = selected === inspected
}

function inspect(name) {
  inspected = name
  lastOutput = null
  $('#terminal').hidden = !name
  $('section').classList.toggle('open', !!name)
  $('#output').textContent = ''
  tree()
  terminalHeader()
  if (name) {
    $('.inspecting').scrollIntoView({block:'nearest', inline:'nearest'})
    refreshTerminal()
  }
}
$('#dismiss').onclick = () => inspect(null)
$('#handoff').onclick = () => switchTo(agent(inspected))

async function refreshTerminal() {
  const name = inspected
  if (!name || pendingTerminal === name) return
  pendingTerminal = name
  const output = $('#output')
  try {
    const response = await fetch('/terminal?name=' + encodeURIComponent(name), {
      headers:{'X-Team':token}, signal:AbortSignal.timeout(5000)
    })
    if (!response.ok) throw Error()
    const rows = await response.json()
    if (name !== inspected || JSON.stringify(rows) === lastOutput) return
    const follow = !lastOutput || output.scrollHeight - output.scrollTop - output.clientHeight < 24
    lastOutput = JSON.stringify(rows)
    const lines = rows.map(row => {
      const prefix = row.stream === 'task' ? row.title + '  ' :
        row.stream === 'tool' ? '$ ' + (row.title && row.title !== row.text ? row.title + ' ' : '') : ''
      return element('div', row.stream, prefix + row.text)
    })
    output.replaceChildren(...lines)
    if (!rows.length) output.textContent = 'No coding activity yet.'
    if (follow) output.scrollTop = output.scrollHeight
  } catch {
    if (name === inspected) {
      lastOutput = null
      output.textContent = 'Terminal unavailable. Retrying…'
    }
  } finally {
    if (pendingTerminal === name) pendingTerminal = null
  }
}

function switchTo(m, local = true) {
  drafts.set(selected, input.value)
  if (local && selected !== m.name) transmit({select:m.name})
  selected = m.name
  input.value = drafts.get(selected) || ''
  notice.textContent = ''
  render()
  $('.selected').scrollIntoView({block:'nearest', inline:'nearest'})
}

function transmit(data) {
  if (socket?.readyState === WebSocket.OPEN) socket.send(JSON.stringify(data))
}

function voiceMenu() {
  const menu = $('#voice')
  menu.replaceChildren(...speakers.map(v => new Option(v, v)))
  if (!speakers.length) menu.add(new Option('Endpoint voice', ''))
  menu.value = voices.get(selected) || speakers[index(agent(selected)) % speakers.length] || ''
  menu.disabled = !speakers.length
}
$('#voice').onchange = e => {
  voices.set(selected, e.target.value)
  transmit({speaker:e.target.value})
}
$('#mute').onclick = e => {
  muted = !muted
  transmit({muted})
  e.target.textContent = muted ? 'Unmute speaker' : 'Mute speaker'
}

function controls() {
  talk.disabled = !socket && !online
  $('#retry').hidden = !socket
  $('#retry').disabled = socket?.readyState !== WebSocket.OPEN
  talk.classList.toggle('live', !!socket)
  talk.textContent = socket ? 'Pause voice' : 'Start voice · desktop mic'
}

$('#retry').onclick = () => {
  notice.textContent = 'Reconnecting · ' + selected
  transmit({select:selected})
}

talk.onclick = () => {
  if (socket) return socket.close()
  const ws = socket = new WebSocket('ws://' + location.host + '/voice')
  controls()
  notice.textContent = 'Connecting to HF-voice…'
  ws.onopen = () => {
    controls()
    transmit({token, name:selected, choices:Object.fromEntries(voices)})
    transmit({muted})
  }
  let error
  ws.onmessage = async e => {
    const data = JSON.parse(e.data)
    if (data.error) { error = data.error; return }
    if (!agent(data.name)) await sync()
    if (data.name !== selected && agent(data.name)) switchTo(agent(data.name), false)
    notice.textContent = data.status + ' · ' + data.name
  }
  ws.onclose = e => {
    socket = null
    controls()
    notice.textContent = error || (e.wasClean ? 'Voice paused' : 'Voice disconnected. Start voice to reconnect.')
  }
}
window.addEventListener('pagehide', () => socket?.close())

function render() {
  const m = agent(selected)
  $('.count').textContent = members.length + (members.length === 1 ? ' agent' : ' agents')
  tree()
  terminalHeader()
  $('#portrait').replaceChildren(portrait(m))
  $('h2').textContent = selected
  $('#role').textContent = m.role
  $('#model').value = m.model
  $('#model').disabled = m.busy
  input.placeholder = 'Message ' + selected + '…'
  $('footer').textContent = 'Click any card to inspect its terminal. Your conversation stays open.'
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
      headers: {'X-Team':token, 'Content-Type':'application/json'},
      signal: AbortSignal.timeout(5000),
      body: JSON.stringify(data)
    })
    if (response.status === 403 && !data) {
      // A restarted server issues a fresh page token. Never replay a request.
      location.reload()
      return
    }
    if (!response.ok) throw Error(await response.text())
    const state = await response.json()
    if (id < applied) return
    applied = id
    if (!online) {
      online = true
      $('#connection').textContent = '● Server connected'
      notice.textContent = ''
      controls()
    }
    if (JSON.stringify(members) === JSON.stringify(state.members)) return
    speakers = state.speakers
    if (!members.length) $('#model').replaceChildren(...state.models.map(n => new Option(n, n)))
    const changedTree = members.length !== state.members.length || members.some((m,i) => m.parent !== state.members[i]?.parent)
    members = state.members
    render()
    if (changedTree) $('.selected').scrollIntoView({block:'nearest', inline:'nearest'})
  } catch (error) {
    if (!data) {
      online = false
      $('#connection').textContent = 'Server offline'
      controls()
      notice.textContent = 'Check the local demo server. Restart it if stopped. This page will retry.'
    } else notice.textContent = error.message
    if (data?.text && selected === data.name && !input.value) input.value = data.text
    if (members.length) $('#model').value = agent(selected).model
  }
}
$('#model').onchange = e => sync({name:selected, model:e.target.value})

function send(text) {
  text = text.trim()
  if (!text) return
  if (!socket) notice.textContent = ''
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
  if (socket) {
    if (socket.readyState === WebSocket.OPEN) transmit({name:selected, text})
    else input.value = text
  } else sync({name:selected, text})
}
$('form').onsubmit = e => { e.preventDefault(); send(input.value) }
window.addEventListener('resize', () => {
  $('.selected')?.scrollIntoView({block:'nearest', inline:'nearest'})
  $('#chat').scrollTop = $('#chat').scrollHeight
})
async function poll() {
  await sync()
  if (online) refreshTerminal()
  setTimeout(poll, 650)
}
poll()
