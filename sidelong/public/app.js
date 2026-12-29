const $ = (id) => document.getElementById(id);
const el = (tag, props = {}, ...kids) => { const n = Object.assign(document.createElement(tag), props); n.append(...kids); return n; };
const shape = () => el('i', { className: 'shape' });
const TEAMS = ['marigold', 'indigo'];
const NAMES = { marigold: 'Marigold', indigo: 'Indigo' };

let s = null;        // latest state from the server
let session = null;  // { code, token }
let source = null;
let clockEnd = null;
let dockKey = '';

// The seat lives in this tab, so a refresh keeps it and a second tab is a second player.
const remember = () => sessionStorage.setItem('sidelong', JSON.stringify(session));
const forget = () => { sessionStorage.removeItem('sidelong'); session = null; s = null; dockKey = ''; source?.close(); };
const urlCode = () => location.pathname.match(/^\/r\/([a-z]{5})$/i)?.[1].toUpperCase();

let toastTimer;
function toast(text) {
  $('toast').textContent = text;
  $('toast').classList.add('show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => $('toast').classList.remove('show'), 2600);
}

async function post(path, body) {
  let res;
  try {
    res = await fetch(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  } catch { throw new Error('No connection. Trying again…'); }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw Object.assign(new Error(data.error || 'Something went wrong.'), { status: res.status });
  return data;
}
async function act(type, extra = {}) {
  try { await post('/api/act', { ...session, turnId: s?.turnId, type, ...extra }); return true; }
  catch (e) { toast(e.message); return false; }
}

/* ---------- connection ---------- */
async function join(opts) {
  const name = $('name').value.trim();
  if (!name) { $('name').focus(); return toast('Enter a name first.'); }
  localStorage.setItem('sidelong-name', name);
  try { session = await post('/api/join', { name, ...opts }); } catch (e) { return toast(e.message); }
  remember();
  history.replaceState(null, '', `/r/${session.code}`);
  connect();
}

function connect() {
  source?.close();
  const mine = new EventSource(`/api/events?${new URLSearchParams(session)}`);
  source = mine;
  mine.onmessage = (e) => {
    s = JSON.parse(e.data);
    clockEnd = s.msLeft === null ? null : Date.now() + s.msLeft;
    render();
  };
  mine.onerror = async () => {
    if (mine.readyState !== EventSource.CLOSED || source !== mine) return; // otherwise the browser retries itself
    try {
      await post('/api/act', { ...session, type: 'ping' });
      setTimeout(connect, 1500);
    } catch (e) {
      if (source !== mine) return;
      if (e.status === 404 || e.status === 401) { forget(); if (e.status === 404) history.replaceState(null, '', '/'); showHome(); toast(e.message); }
      else setTimeout(connect, 2000);
    }
  };
}
// Keeps free hosts, which sleep without incoming requests, awake while someone is looking at the game.
setInterval(() => { if (session && !document.hidden) post('/api/act', { ...session, type: 'ping' }).catch(() => {}); }, 240_000);

/* ---------- rendering ---------- */
function showHome() {
  $('home').hidden = false;
  $('room').hidden = true;
  $('name').value = localStorage.getItem('sidelong-name') ?? '';
  const code = urlCode();
  $('join-go').textContent = code ? `Join room ${code}` : 'Create a room';
  $('code-form').hidden = !!code;
  document.title = 'Sidelong';
}

const me = () => s.players.find((p) => p.id === s.me);
const seats = (team, role) => s.players.filter((p) => p.team === team && p.role === role);
const person = (p) => el('p', { className: `person${p.online ? '' : ' away'}${p.id === s.me ? ' me' : ''}`,
  textContent: p.name + (p.id === s.me ? ' (you)' : p.online ? '' : ' (away)') });

function render() {
  $('home').hidden = true;
  $('room').hidden = false;
  const lobby = s.phase === 'lobby';
  $('lobby').hidden = !lobby;
  $('game').hidden = lobby;
  $('score').replaceChildren(...TEAMS.map((t) => {
    const n = lobby ? s.wins[t] : s.left[t];
    const span = el('span', { className: `${t}${lobby || s.turn === t ? ' on' : ''}` }, shape(), String(n));
    span.setAttribute('aria-label', lobby ? `${NAMES[t]}: ${n} rounds won` : `${NAMES[t]}: ${n} words left`);
    span.title = span.getAttribute('aria-label');
    return span;
  }));
  if (lobby) renderLobby(); else renderGame();
}

function renderLobby() {
  dockKey = '';
  const host = s.host === s.me;
  $('lobby-sub').textContent = `Room ${s.code}. Guides give the clues, seekers find the words.`;
  $('teams').replaceChildren(...TEAMS.map((t) => {
    const box = el('section', { className: `team ${t}` }, el('h2', {}, shape(), NAMES[t]));
    for (const [role, title] of [['guide', 'Guide'], ['seeker', 'Seekers']]) {
      const people = seats(t, role);
      box.append(el('h3', { textContent: title }), ...people.map(person));
      const mine = people.some((p) => p.id === s.me);
      if (!mine && (role === 'seeker' || !people.some((p) => p.online)))
        box.append(el('button', { textContent: role === 'guide' ? 'Be the guide' : 'Join seekers', onclick: () => act('sit', { team: t, role }) }));
    }
    return box;
  }));
  const idle = s.players.filter((p) => !p.team && p.online).map((p) => p.name);
  $('watching').textContent = idle.length ? `No seat yet: ${idle.join(', ')}` : '';
  $('timer').value = String(s.settings.timer);
  $('gentle').value = s.settings.gentle ? '1' : '0';
  $('timer').disabled = $('gentle').disabled = !host;
  $('shuffle').hidden = $('start').hidden = !host;
  const ready = TEAMS.every((t) => seats(t, 'guide').length && seats(t, 'seeker').length);
  $('start').disabled = !ready;
  const boss = s.players.find((p) => p.id === s.host)?.name;
  $('start-hint').textContent = !ready ? 'Each team needs one guide and at least one seeker.' : host ? '' : `Waiting for ${boss} to start.`;
}

function renderGame() {
  const m = me();
  const over = s.phase === 'over';
  const myTurn = !over && m.team === s.turn;
  const guessing = myTurn && s.phase === 'guess' && m.role === 'seeker';
  const board = $('board');
  board.className = `board${m.role === 'guide' && !over ? ' guide' : ''}`;

  // Tiles are kept between updates so that reveals animate instead of redrawing.
  while (board.children.length < s.tiles.length) {
    const index = board.children.length;
    board.append(el('button', { className: 'tile', onclick: () => act('pick', { index }) },
      shape(), el('span', { className: 'word' }), el('span', { className: 'picks' })));
  }
  s.tiles.forEach((t, i) => {
    const tile = board.children[i];
    const picks = s.picks.filter((p) => p.tile === i);
    tile.className = ['tile', t.kind, t.open && 'open', !t.open && t.kind && 'key',
      picks.some((p) => p.player === s.me) && 'picked'].filter(Boolean).join(' ');
    tile.disabled = t.open || !guessing;
    tile.children[1].textContent = t.word;
    tile.setAttribute('aria-label', t.word + (t.kind ? `, ${t.kind}` : '') + (t.open ? ', opened' : ''));
    tile.children[2].replaceChildren(...picks.slice(0, 4).map((p) =>
      el('span', { textContent: [...(s.players.find((x) => x.id === p.player)?.name ?? '?')].slice(0, 2).join('') })));
  });

  const team = NAMES[s.turn];
  let main;
  if (over) main = `${NAMES[s.winner]} wins the round`;
  else if (s.phase === 'clue') main = myTurn && m.role === 'guide' ? 'Your turn to give a clue' : `${team}’s guide is thinking`;
  else main = `${s.clue.word} · ${s.clue.count ?? 'echo'}`;
  $('status-main').textContent = main;
  tick();
  document.title = myTurn && (guessing || (s.phase === 'clue' && m.role === 'guide')) ? 'Your turn · Sidelong' : 'Sidelong';

  renderDock(m, guessing);
  $('log').replaceChildren(...(s.log.length ? s.log.toReversed().map((c) => el('li', { className: c.team },
    el('b', {}, shape(), `${c.word} · ${c.count ?? 'echo'}`),
    ...c.guesses.map((g) => el('span', { className: g.kind }, shape(), g.word)))) : [el('li', { className: 'hint', textContent: 'None yet.' })]));

  const roster = s.players.filter((p) => p.team).sort((a, b) => TEAMS.indexOf(a.team) - TEAMS.indexOf(b.team) || a.role.localeCompare(b.role))
    .map((p) => { const row = person(p); row.classList.add(p.team); row.prepend(shape()); if (p.role === 'guide') row.append(el('small', { textContent: 'guide' })); return row; });
  if (!over && !s.sawKey) {
    for (const t of m.team ? [m.team] : TEAMS) {
      if (!m.team) roster.push(el('button', { textContent: `Join ${NAMES[t]}`, onclick: () => act('sit', { team: t, role: 'seeker' }) }));
      if (!seats(t, 'guide').some((p) => p.online)) roster.push(el('button', { textContent: `Take over as ${NAMES[t]} guide`, onclick: () => act('sit', { team: t, role: 'guide' }) }));
    }
  }
  $('roster').replaceChildren(...roster);
}

function statusSub() {
  if (s.phase === 'over') return s.reason === 'static' ? `${NAMES[s.winner === 'indigo' ? 'marigold' : 'indigo']} opened a static word` : 'All of their words are open';
  const parts = [];
  if (s.phase === 'guess') parts.push(`${NAMES[s.turn]} guessing`, s.clue.left === null ? 'unlimited guesses' : `${s.clue.left} ${s.clue.left === 1 ? 'guess' : 'guesses'} left`);
  if (clockEnd) { const t = Math.max(0, Math.ceil((clockEnd - Date.now()) / 1000)); parts.push(`${Math.floor(t / 60)}:${String(t % 60).padStart(2, '0')}`); }
  return parts.join(' · ');
}
function tick() {
  if (!s || s.phase === 'lobby') return;
  const text = statusSub();
  if ($('status-sub').textContent !== text) $('status-sub').textContent = text;
}
setInterval(tick, 250);

function renderDock(m, guessing) {
  const dock = $('dock');
  const clueing = s.phase === 'clue' && m.team === s.turn && m.role === 'guide';
  const picked = s.picks.find((p) => p.player === s.me)?.tile;
  const host = s.host === s.me;
  // Rebuild only when the controls change, so a half-typed clue survives other people's updates.
  const key = [s.phase, s.turnId, clueing, guessing, picked, host, m.team, m.role].join();
  if (key === dockKey) return;
  dockKey = key;
  if (s.phase === 'over') {
    dock.replaceChildren(...(host ? [
      el('button', { className: 'primary', textContent: 'Play again', onclick: () => act('start') }),
      el('button', { textContent: 'Change teams', onclick: () => act('lobby') }),
    ] : [el('p', { textContent: 'Waiting for the host to start another round.' })]));
  } else if (clueing) {
    const word = el('input', { maxLength: 24, placeholder: 'One word', autocomplete: 'off', spellcheck: false });
    word.setAttribute('aria-label', 'Clue');
    const count = el('select', {}, ...[1, 2, 3, 4, 5, 6, 7, 8].map((n) => el('option', { value: n, textContent: n })));
    if (s.echo[m.team]) count.append(el('option', { value: 'echo', textContent: 'Echo' }));
    count.value = '2';
    count.setAttribute('aria-label', 'How many words');
    const form = el('form', {}, word, count, el('button', { className: 'primary', textContent: 'Give clue' }));
    form.onsubmit = (e) => {
      e.preventDefault();
      act('clue', { word: word.value, count: Number(count.value) || null, echo: count.value === 'echo' });
    };
    dock.replaceChildren(form);
    if (matchMedia('(hover: hover)').matches) word.focus();
  } else if (guessing) {
    dock.replaceChildren(
      el('button', { className: 'primary reveal', disabled: picked === undefined,
        textContent: picked === undefined ? 'Pick a word' : `Reveal ${s.tiles[picked].word}`, onclick: () => act('reveal', { index: picked }) }),
      el('button', { textContent: 'End turn', onclick: () => act('end') }));
  } else {
    dock.replaceChildren(el('p', { textContent: !m.team ? 'You’re watching this round.'
      : m.role === 'guide' && m.team === s.turn ? 'Your team is guessing. Keep a straight face.'
      : m.team === s.turn ? 'Your guide is choosing a clue.' : `Waiting for ${NAMES[s.turn]}.` }));
  }
}

/* ---------- controls ---------- */
$('join').onsubmit = (e) => { e.preventDefault(); const code = urlCode(); join(code ? { code } : { create: true }); };
$('code-form').onsubmit = (e) => { e.preventDefault(); join({ code: $('code').value.trim() }); };
$('leave').onclick = async () => {
  if (s && s.phase !== 'lobby' && s.phase !== 'over' && me().team && !confirm('Leave this round?')) return;
  const old = session;
  forget();
  history.replaceState(null, '', '/');
  showHome();
  await post('/api/act', { ...old, type: 'leave' }).catch(() => {});
};
$('invite').onclick = async () => {
  const link = `${location.origin}/r/${s.code}`;
  try { await navigator.clipboard.writeText(link); toast('Invite link copied'); } catch { prompt('Copy this link:', link); }
};
$('shuffle').onclick = () => act('shuffle');
$('start').onclick = () => act('start');
$('timer').onchange = (e) => act('settings', { timer: Number(e.target.value) });
$('gentle').onchange = (e) => act('settings', { gentle: e.target.value === '1' });
for (const b of document.querySelectorAll('[data-rules]')) b.onclick = () => $('rules').showModal();

try { session = JSON.parse(sessionStorage.getItem('sidelong')); } catch { /* start fresh */ }
if (session && (!urlCode() || urlCode() === session.code)) { history.replaceState(null, '', `/r/${session.code}`); connect(); }
else { session = null; showHome(); }
