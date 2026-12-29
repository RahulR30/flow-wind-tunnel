import { randomInt } from 'node:crypto';
import { WORDS } from './words.js';

export const TEAMS = ['marigold', 'indigo'];
export const SIZE = 24;
export const TIMERS = [0, 60, 120, 180];
export const other = (t) => (t === TEAMS[0] ? TEAMS[1] : TEAMS[0]);

export class GameError extends Error {}
const need = (ok, msg) => { if (!ok) throw new GameError(msg); };

function shuffle(list) {
  const a = [...list];
  for (let i = a.length - 1; i > 0; i--) {
    const j = randomInt(i + 1);
    [a[i], a[j]] = [a[j], a[i]];
  }
  return a;
}

const letters = (s) => s.toLowerCase().normalize('NFKD').replace(/[^\p{L}\p{N}]/gu, '');
// "candles" is still "candle".
const stem = (s) => { const w = letters(s); return w.length > 3 ? w.replace(/(es|s)$/, '').replace(/e$/, '') : w; };

export class Room {
  constructor(code) {
    this.code = code;
    this.players = new Map(); // id -> { id, name, team, role, online, saw }
    this.host = null;
    this.settings = { timer: 0, gentle: false };
    this.phase = 'lobby'; // lobby | clue | guess | over
    this.used = new Set();
    this.wins = { marigold: 0, indigo: 0 };
    this.first = TEAMS[randomInt(2)];
    this.resetBoard();
  }

  resetBoard() {
    this.tiles = [];
    this.log = [];
    this.clue = null;
    this.turn = null;
    this.turnId = 0;
    this.winner = null;
    this.reason = null;
    this.picks = new Map(); // player id -> tile index
    this.echo = { marigold: true, indigo: true };
    this.deadline = null;
  }

  get playing() { return this.phase === 'clue' || this.phase === 'guess'; }

  add(id, name) {
    if (this.players.size >= 40) {
      const gone = [...this.players.values()].find((p) => !p.online && !p.team);
      need(gone, 'This room is full.');
      this.players.delete(gone.id);
    }
    const p = { id, name, team: null, role: null, online: false, saw: false };
    this.players.set(id, p);
    this.host ??= id;
    return p;
  }

  remove(id) {
    this.players.delete(id);
    this.picks.delete(id);
    if (this.host === id) this.passHost();
  }

  passHost() {
    const next = [...this.players.values()].find((p) => p.online);
    if (next) this.host = next.id;
    else if (!this.players.has(this.host)) this.host = [...this.players.keys()][0] ?? null;
  }

  members(team, role) {
    return [...this.players.values()].filter((p) => p.team === team && p.role === role);
  }

  sit(id, team, role) {
    const p = this.players.get(id);
    need(TEAMS.includes(team) && ['guide', 'seeker'].includes(role), 'Unknown seat.');
    if (p.team === team && p.role === role) return;
    if (this.playing) {
      need(!p.saw, 'You have seen the key, so you sit out until the next round.');
      need(!p.team || p.team === team, 'You can switch teams after this round.');
    }
    if (role === 'guide') {
      const [current] = this.members(team, 'guide');
      need(!current || !current.online, 'That team already has a guide.');
      if (current) current.team = current.role = null;
      if (this.playing) p.saw = true;
    }
    p.team = team;
    p.role = role;
    this.picks.delete(id);
  }

  stand(id) {
    need(!this.playing, 'Wait for the round to finish.');
    const p = this.players.get(id);
    p.team = p.role = null;
  }

  shuffleTeams() {
    need(!this.playing, 'Wait for the round to finish.');
    const online = shuffle([...this.players.values()].filter((p) => p.online));
    for (const p of this.players.values()) p.team = p.role = null;
    online.forEach((p, i) => {
      p.team = TEAMS[i % 2];
      p.role = i < 2 ? 'guide' : 'seeker';
    });
  }

  configure({ timer, gentle }) {
    need(!this.playing, 'Settings are locked during a round.');
    if (TIMERS.includes(timer)) this.settings.timer = timer;
    if (typeof gentle === 'boolean') this.settings.gentle = gentle;
  }

  start(pool = WORDS) {
    need(!this.playing, 'A round is already running.');
    for (const t of TEAMS) {
      need(this.members(t, 'guide').length && this.members(t, 'seeker').length,
        'Each team needs one guide and at least one seeker.');
    }
    this.resetBoard();
    let fresh = pool.filter((w) => !this.used.has(w));
    if (fresh.length < SIZE) { this.used.clear(); fresh = pool; }
    const words = shuffle(fresh).slice(0, SIZE);
    words.forEach((w) => this.used.add(w));
    const kinds = shuffle([
      ...Array(8).fill(this.first), ...Array(7).fill(other(this.first)),
      ...Array(7).fill('quiet'), ...Array(2).fill('static'),
    ]);
    this.tiles = words.map((word, i) => ({ word, kind: kinds[i], open: false }));
    for (const p of this.players.values()) p.saw = p.role === 'guide';
    this.turn = this.first;
    this.first = other(this.first); // alternate the opening team each round
    this.enter('clue');
  }

  enter(phase) {
    this.phase = phase;
    this.turnId++;
    this.picks.clear();
    this.deadline = this.playing && this.settings.timer
      ? Date.now() + this.settings.timer * 1000 : null;
  }

  onTurn(id, role, phase) {
    const p = this.players.get(id);
    need(this.phase === phase && p.team === this.turn && p.role === role, 'It is not your turn.');
    return p;
  }

  giveClue(id, word, count, echo = false) {
    const p = this.onTurn(id, 'guide', 'clue');
    word = String(word ?? '').trim();
    need(word && word.length <= 24, 'Give a clue of up to 24 letters.');
    need(!/\s/.test(word) && letters(word), 'A clue is a single word.');
    need(!this.tiles.some((t) => !t.open && stem(t.word) === stem(word)), 'That word is on the board.');
    if (echo) {
      need(this.echo[this.turn], 'Your team has already used its echo.');
      this.echo[this.turn] = false;
    } else {
      need(Number.isInteger(count) && count >= 1 && count <= 8, 'Pick a number from 1 to 8.');
    }
    this.clue = { word, count: echo ? null : count, left: echo ? null : count + 1 };
    this.log.push({ team: this.turn, by: p.name, word, count: this.clue.count, guesses: [] });
    this.enter('guess');
  }

  pick(id, index) {
    this.onTurn(id, 'seeker', 'guess');
    need(this.tiles[index] && !this.tiles[index].open, 'That word is already open.');
    if (this.picks.get(id) === index) this.picks.delete(id);
    else this.picks.set(id, index);
  }

  reveal(id, index) {
    this.onTurn(id, 'seeker', 'guess');
    const tile = this.tiles[index];
    need(tile && !tile.open, 'That word is already open.');
    const team = this.turn;
    this.open(tile);
    if (this.phase === 'over') return;
    if (tile.kind === 'static') {
      if (!this.settings.gentle) return this.finish(other(team), 'static');
      const gift = shuffle(this.tiles.filter((t) => !t.open && t.kind === other(team)))[0];
      this.open(gift);
      if (this.phase !== 'over') this.pass();
      return;
    }
    if (tile.kind !== team) return this.pass();
    for (const [pid, i] of this.picks) if (i === index) this.picks.delete(pid);
    if (this.clue.left !== null && --this.clue.left === 0) this.pass();
  }

  open(tile) {
    tile.open = true;
    this.log.at(-1).guesses.push({ word: tile.word, kind: tile.kind });
    if (TEAMS.includes(tile.kind) && this.remaining(tile.kind) === 0) this.finish(tile.kind, 'words');
  }

  endTurn(id) {
    this.onTurn(id, 'seeker', 'guess');
    this.pass();
  }

  pass() {
    this.turn = other(this.turn);
    this.clue = null;
    this.enter('clue');
  }

  finish(team, reason) {
    this.winner = team;
    this.reason = reason;
    this.wins[team]++;
    this.enter('over');
  }

  toLobby() {
    this.phase = 'lobby';
    this.resetBoard();
    for (const p of this.players.values()) p.saw = false;
  }

  remaining(team) { return this.tiles.filter((t) => t.kind === team && !t.open).length; }

  /** Everything one player may know. Hidden tile kinds never leave the server for anyone but guides. */
  view(id) {
    const me = this.players.get(id);
    const key = this.phase === 'over' || (this.playing && me.role === 'guide');
    return {
      code: this.code, phase: this.phase, me: id, host: this.host, settings: this.settings,
      players: [...this.players.values()].map(({ id, name, team, role, online }) => ({ id, name, team, role, online })),
      sawKey: this.playing && me.saw,
      tiles: this.tiles.map((t) => ({ word: t.word, open: t.open, kind: t.open || key ? t.kind : null })),
      turn: this.turn, turnId: this.turnId, clue: this.clue, log: this.log, echo: this.echo,
      picks: [...this.picks].map(([player, tile]) => ({ player, tile })),
      left: Object.fromEntries(TEAMS.map((t) => [t, this.remaining(t)])),
      wins: this.wins, winner: this.winner, reason: this.reason,
      msLeft: this.deadline ? Math.max(0, this.deadline - Date.now()) : null,
    };
  }
}
