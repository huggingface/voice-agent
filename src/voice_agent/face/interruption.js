// Ported from speech-to-speech's demo/ui/chat.js. Keep the complete reply in
// the DOM, crossing out only the part missing from the server's heard text.
function strikeUnheard(body, heard) {
  const shown = body.textContent || ''
  let cut = 0
  for (const char of heard.replace(/\s+/g, '')) {
    while (cut < shown.length && /\s/.test(shown[cut])) cut++
    if (!shown.startsWith(char, cut)) {
      body.textContent = heard  // a correction need not be a literal prefix
      return
    }
    cut += char.length  // count emoji as code points, slice by UTF-16 units
  }
  const kept = shown.slice(0, cut).trimEnd(), unheard = shown.slice(cut).trim()
  body.replaceChildren()
  if (kept) body.append(kept)
  if (unheard) {
    const struck = document.createElement('s')
    struck.className = 'unheard'
    struck.textContent = unheard
    struck.style.setProperty('--strike-ms', `${Math.min(1400, Math.max(450, unheard.length * 22))}ms`)
    body.append(kept ? ' ' : '', struck)
  }
}
