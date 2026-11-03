// Pixel characters. Each letter of a map is a colour from `pal`; '.' is empty.
// claude and codex come from the claude-talking prototype. hf is variation A2, approved by Leandro;
// opencode is a placeholder until we draw a proper one.
// mouth: a dark rect at (cx, y) in map pixels; shapes[level] = [width, height] for levels 0..3.
// eyes / arms: which map letters blink and glance / go up when the mascot is picked up ('' = none).
const CHARS = {
  hf: {
    // flat, Clawd-style HF mascot: no legs, softly rounded corners, orange hands
    name: 'Hugging Face', cell: [10, 10], eyes: 'k', arms: 'h',
    pal: { '#': '#ffd21e', h: '#ff9d0b', k: '#3a3b45' },
    map: [
      '.....########.....',
      '....##########....',
      '...###k####k###...',
      '...###k####k###...',
      '.hh############hh.',
      '.hh############hh.',
      '....##########....',
      '.....########.....',
    ],
    // closed: a thin smile bar; talking opens it downwards
    mouth: { cx: 90, y: 52, shapes: [[30, 6], [30, 10], [30, 14], [30, 18]], color: '#3a3b45' },
  },
  claude: {
    name: 'Claude Code', cell: [10, 20], eyes: 'k', arms: 'LR',
    pal: { '#': '#d97757', L: '#d97757', R: '#d97757', k: '#000' },
    map: [
      '...############...',
      '...##k######k##...',
      '.LL############RR.',
      '...############...',
      '....#.#....#.#....',
    ],
    mouth: { cx: 90, y: 50, shapes: [[0, 0], [20, 5], [30, 10], [30, 20]], color: '#000' },
  },
  codex: {
    name: 'Codex', cell: [10, 10], eyes: '', arms: '',
    pal: { '#': '#8b9cff', f: '#1a1f36' },
    map: [
      '......####........',
      '....########......',
      '..###########.###.',
      '.###ff###########.',
      '#####ff###########',
      '######ff##########',
      '#####ff###########',
      '####ff############',
      '.################.',
      '..######..######..',
      '...#..#....#..#...',
    ],
    // the '_' of '>_' is the mouth: always showing, grows upwards when it talks
    mouth: { cx: 105, y: 80, anchor: 'bottom', shapes: [[30, 10], [30, 10], [30, 15], [30, 20]], color: '#1a1f36' },
  },
  opencode: {
    name: 'OpenCode', cell: [10, 10], eyes: 'k', arms: '',
    pal: { '#': '#2b2b2b', w: '#f2f2f2', k: '#2b2b2b' },
    map: [
      '..##########..',
      '.############.',
      '##wwwwwwwwww##',
      '##w########w##',
      '##w#kw##kw#w##',
      '##w#kk##kk#w##',
      '##w########w##',
      '##w########w##',
      '##wwwwwwwwww##',
      '.############.',
      '..##......##..',
    ],
    mouth: { cx: 70, y: 70, shapes: [[0, 0], [20, 5], [30, 10], [30, 10]], color: '#f2f2f2' },
  },
}
