// Pixel characters. Each letter of a map is a colour from `pal`; '.' is empty.
// claude and codex come from the claude-talking prototype. hug, mumble, pip and hoot are the shortlisted default
// mascots (issue #6); hf is the earlier default, variation A2;
// opencode is a placeholder until we draw a proper one.
// mouth: a dark rect at (cx, y) in map pixels; shapes[level] = [width, height] for levels 0..3.
// eyes / arms: which map letters blink and glance / go up when the mascot is picked up ('' = none).
// eyeBg: the map letter painted behind an eye (default '#', the body).
const CHARS = {
  hug: {
    // Hug, by hiring-cc: the 🤗 pose, hands wrapped round the front; the default (?mascot= / --mascot picks another)
    name: 'Hugging Face', cell: [10, 10], eyes: 'k', arms: 'h',
    pal: { '#': '#ffd21e', h: '#ff9d0b', k: '#3a3b45', c: '#ff9f6e' },
    map: [
      '.....########.....',
      '...############...',
      '..##############..',
      '.###k########k###.',
      '.###k########k###.',
      '.#cc##########cc#.',
      '.################.',
      'hhh############hhh',
      'hhhh##########hhhh',
      '.hhh.########.hhh.',
    ],
    mouth: { cx: 90, y: 60, shapes: [[30,  6],  [30,  10],  [34,  14],  [34,  18]], color: '#3a3b45' },
  },
  mumble: {
    // Mumble, by hiring-cc: a mint listener whose ears pop up when it is picked up
    name: 'Mumble', cell: [10, 10], eyes: 'k', arms: 'eE',
    pal: { '#': '#3ccf9e', e: '#3ccf9e', E: '#ff8fb1', k: '#1d2b2a', f: '#26a37a' },
    map: [
      '..ee..........ee..',
      '.eEe..........eEe.',
      '.eEe..........eEe.',
      '.eEee........eeEe.',
      '..eee.######.eee..',
      '...############...',
      '..##############..',
      '..###k######k###..',
      '..###k######k###..',
      '..##############..',
      '...############...',
      '....##########....',
      '....ff......ff....',
    ],
    mouth: { cx: 90, y: 92, shapes: [[20,  4],  [20,  8],  [24,  12],  [24,  16]], color: '#1d2b2a' },
  },
  pip: {
    // Pip, by voice-agent-cc: a pink sprout creature with two leaves, stubby arms and feet
    name: 'Pip', cell: [9, 9], eyes: 'k', arms: 'a',
    pal: { '#': '#ff8fab', a: '#ff8fab', s: '#3fb950', k: '#2d1b2e', f: '#d6587a' },
    map: [
      '......ss...ss.......',
      '.......ss.ss........',
      '.........s..........',
      '.........ss.........',
      '.......######.......',
      '......########......',
      '.....##k####k##.....',
      '.....##k####k##.....',
      '..a..##########..a..',
      '...aa##########aa...',
      '.....##########.....',
      '......########......',
      '.......######.......',
      '......ff....ff......',
    ],
    mouth: { cx: 90, y: 80, shapes: [[9,  4],  [18,  6],  [18,  10],  [18,  14]], color: '#2d1b2e' },
  },
  hoot: {
    // Hoot, by voice-agent-ag: a tufted owl; its wings lift when it is picked up
    name: 'Hoot', cell: [10, 10], eyes: 'k', arms: 'v', eyeBg: 'w',
    pal: { '#': '#5b21b6', v: '#7c3aed', w: '#fef3c7', k: '#1e1b4b', g: '#f59e0b' },
    map: [
      '..gg..........gg..',
      '...##.######.##...',
      '..##############..',
      '..##wwww##wwww##..',
      '..##wkww##wwkw##..',
      '.vv#wkwwggwwkw#vv.',
      '.vv#wwwwggwwww#vv.',
      '.vv############vv.',
      '..####wwwwww####..',
      '...###wwwwww###...',
      '....gg......gg....',
    ],
    mouth: { cx: 90, y: 62, shapes: [[0,  0],  [20,  8],  [24,  14],  [28,  20]], color: '#ea580c' },
  },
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
