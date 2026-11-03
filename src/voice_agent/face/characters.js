// Pixel characters. Each letter of a map is a colour from `pal`; '.' is empty.
// claude and codex come from the claude-talking prototype. hf is variation B (waving);
// opencode is a placeholder until we draw a proper one.
// mouth: a dark rect at (cx, y) in map pixels; shapes[level] = [width, height] for levels 0..3.
const CHARS = {
  hf: {
    name: 'Hugging Face', cell: [10, 10],
    pal: { '#': '#ffd21e', o: '#3a3b45', h: '#ff9d0b', d: '#d97a00', k: '#3a3b45', w: '#ffffff', m: '#3a3b45', t: '#ff323d' },
    map: [
      ".........oooooooo.........",
      ".......oo########oo.......",
      "......o############o......",
      ".....o##############o.....",
      ".oooo################oooo.",
      "ohhhho##############ohhhho",
      "ohhhho##kw######kw##ohhhho",
      "oddddo##kk######kk##oddddo",
      "ohhhho##kk######kk##ohhhho",
      "oddddo##############oddddo",
      ".oooo################oooo.",
      "...o###m##########m###o...",
      "...o###mmmmmmmmmmmm###o...",
      "...o####mmmmmmmmmm####o...",
      "....o####mmmttmmm####o....",
      "....o#####mttttm#####o....",
      ".....o##############o.....",
      "......o############o......",
      ".......oo########oo.......",
      ".........oooooooo........."
    ],
    // the smile is part of the map; talking opens it further down
    mouth: { cx: 130, y: 160, shapes: [[0, 0], [40, 10], [60, 10], [60, 20]], color: '#3a3b45' },
  },
  claude: {
    name: 'Claude Code', cell: [10, 20],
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
    name: 'Codex', cell: [10, 10],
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
    name: 'OpenCode', cell: [10, 10],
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
