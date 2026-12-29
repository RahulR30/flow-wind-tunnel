import test from 'node:test';
import assert from 'node:assert/strict';
import { Room, other, SIZE } from '../game.js';
import { WORDS } from '../words.js';

function setup(settings = {}) {
  const r = new Room('TESTS');
  for (const [id, team, role] of [['mg', 'marigold', 'guide'], ['ms', 'marigold', 'seeker'], ['ig', 'indigo', 'guide'], ['is', 'indigo', 'seeker']]) {
    r.add(id, id).online = true;
    r.sit(id, team, role);
  }
  r.configure(settings);
  r.start();
  return r;
}
const guide = (r) => r.turn[0] + 'g';
const seeker = (r) => r.turn[0] + 's';
const find = (r, kind) => r.tiles.findIndex((t) => t.kind === kind && !t.open);

test('word list is unique and big enough', () => {
  assert.equal(new Set(WORDS).size, WORDS.length);
  assert.ok(WORDS.length >= SIZE * 10);
});

test('board is dealt 8/7/7/2', () => {
  const r = setup();
  const n = (k) => r.tiles.filter((t) => t.kind === k).length;
  assert.deepEqual([n(r.turn), n(other(r.turn)), n('quiet'), n('static')], [8, 7, 7, 2]);
});

test('only guides can see hidden kinds', () => {
  const r = setup();
  r.add('w', 'watcher');
  for (const id of ['ms', 'is', 'w']) assert.ok(r.view(id).tiles.every((t) => t.kind === null));
  assert.ok(r.view('mg').tiles.every((t) => t.kind));
});

test('correct guesses run to count + 1, then the turn passes', () => {
  const r = setup(); const team = r.turn; const who = seeker(r);
  r.giveClue(guide(r), 'zzz', 1);
  r.reveal(who, find(r, team));
  assert.equal(r.turn, team);
  r.reveal(who, find(r, team));
  assert.equal(r.turn, other(team));
  assert.throws(() => r.reveal(who, find(r, team)), /not your turn/);
});

test('quiet and rival words end the turn', () => {
  for (const kind of ['quiet', 'rival']) {
    const r = setup(); const team = r.turn;
    r.giveClue(guide(r), 'zzz', 3);
    r.reveal(seeker(r), find(r, kind === 'rival' ? other(team) : kind));
    assert.equal(r.turn, other(team));
    assert.equal(r.phase, 'clue');
  }
});

test('static loses the round, or gives a word away when gentle', () => {
  const hard = setup(); const a = hard.turn;
  hard.giveClue(guide(hard), 'zzz', 1);
  hard.reveal(seeker(hard), find(hard, 'static'));
  assert.deepEqual([hard.phase, hard.winner], ['over', other(a)]);

  const soft = setup({ gentle: true }); const b = soft.turn; const before = soft.remaining(other(b));
  soft.giveClue(guide(soft), 'zzz', 1);
  soft.reveal(seeker(soft), find(soft, 'static'));
  assert.deepEqual([soft.phase, soft.turn, soft.remaining(other(b))], ['clue', other(b), before - 1]);
});

test('echo is unlimited, once per round, and can win', () => {
  const r = setup(); const team = r.turn; const g = guide(r); const who = seeker(r);
  r.giveClue(g, 'zzz', null, true);
  r.endTurn(who);
  r.giveClue(guide(r), 'zzz', 1); r.endTurn(seeker(r));
  assert.throws(() => r.giveClue(g, 'zzz', null, true), /already used/);
  r.giveClue(g, 'zzz', 8);
  while (r.phase !== 'over') r.reveal(who, find(r, team));
  assert.equal(r.winner, team);
});

test('opening the last rival word makes the rival win', () => {
  const r = setup(); const team = r.turn; const rival = other(team);
  r.tiles.filter((t) => t.kind === rival).slice(1).forEach((t) => { t.open = true; });
  r.giveClue(guide(r), 'zzz', 1);
  r.reveal(seeker(r), find(r, rival));
  assert.equal(r.winner, rival);
});

test('illegal clues are refused', () => {
  const r = setup(); const g = guide(r);
  assert.throws(() => r.giveClue(g, 'two words', 1), /single word/);
  assert.throws(() => r.giveClue(g, r.tiles[0].word.toUpperCase() + 's', 1), /on the board/);
  assert.throws(() => r.giveClue(g, 'zzz', 0), /number/);
  assert.throws(() => r.giveClue(seeker(r), 'zzz', 1), /not your turn/);
});

test('someone who saw the key cannot become a seeker mid-round', () => {
  const r = setup();
  r.players.get('mg').online = false;
  r.add('new', 'new').online = true;
  r.sit('new', 'marigold', 'guide');
  assert.throws(() => r.sit('mg', 'indigo', 'seeker'), /seen the key/);
});
