import http from 'node:http';
import { randomBytes, randomInt } from 'node:crypto';
import { readFileSync, readdirSync } from 'node:fs';
import { extname } from 'node:path';
import { fileURLToPath } from 'node:url';
import { Room, GameError } from './game.js';

const MAX_ROOMS = 5000;
const IDLE_MS = 30 * 60_000; // an empty room survives this long
const rooms = new Map(); // code -> { room, tokens, streams, touched, timer }

const TYPES = { '.html': 'text/html; charset=utf-8', '.js': 'text/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8', '.svg': 'image/svg+xml', '.woff2': 'font/woff2' };
const dir = fileURLToPath(new URL('./public/', import.meta.url));
// Loading the few assets once also means a request path never touches the disk.
const files = new Map(readdirSync(dir).filter((f) => TYPES[extname(f)])
  .map((f) => ['/' + f, { body: readFileSync(dir + f), type: TYPES[extname(f)] }]));

const HEADERS = {
  'Content-Security-Policy': "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
  'X-Content-Type-Options': 'nosniff',
  'Referrer-Policy': 'no-referrer',
};

class HttpError extends Error { constructor(status, msg) { super(msg); this.status = status; } }

function newCode() {
  const abc = 'BCDFGHJKMNPQRSTVWXZ';
  for (;;) {
    const code = Array.from({ length: 5 }, () => abc[randomInt(abc.length)]).join('');
    if (!rooms.has(code)) return code;
  }
}

function broadcast(entry) {
  entry.touched = Date.now();
  clearTimeout(entry.timer);
  const { room } = entry;
  if (room.deadline) {
    const turnId = room.turnId;
    entry.timer = setTimeout(() => {
      if (room.turnId !== turnId || !room.playing) return;
      room.pass();
      broadcast(entry);
    }, Math.max(0, room.deadline - Date.now()));
    entry.timer.unref();
  }
  for (const [id, set] of entry.streams) {
    if (!room.players.has(id)) continue;
    const msg = `data: ${JSON.stringify(room.view(id))}\n\n`;
    for (const res of set) res.write(msg);
  }
}

async function readJson(req) {
  let size = 0;
  const parts = [];
  for await (const c of req) {
    if ((size += c.length) > 4096) throw new HttpError(413, 'Too large.');
    parts.push(c);
  }
  try {
    const v = JSON.parse(Buffer.concat(parts).toString());
    if (v && typeof v === 'object') return v;
  } catch { /* fall through */ }
  throw new HttpError(400, 'Bad request.');
}

const find = (code) => {
  const entry = rooms.get(String(code ?? '').toUpperCase());
  if (!entry) throw new HttpError(404, 'That room no longer exists.');
  return entry;
};
const auth = (code, token) => {
  const entry = find(code);
  const id = entry.tokens.get(token);
  if (!id || !entry.room.players.has(id)) throw new HttpError(401, 'Please join the room again.');
  return { entry, id };
};

function join(body) {
  const name = String(body.name ?? '').replace(/\s+/g, ' ').trim().slice(0, 18);
  if (!name) throw new HttpError(400, 'Enter a name first.');
  let entry;
  if (body.create) {
    if (rooms.size >= MAX_ROOMS) throw new HttpError(503, 'The server is full. Try again shortly.');
    const code = newCode();
    entry = { room: new Room(code), tokens: new Map(), streams: new Map(), touched: Date.now() };
    rooms.set(code, entry);
  } else entry = find(body.code);
  const id = randomBytes(6).toString('hex');
  const token = randomBytes(18).toString('base64url');
  entry.room.add(id, name);
  entry.tokens.set(token, id);
  broadcast(entry);
  return { code: entry.room.code, token };
}

function act(body) {
  const { entry, id } = auth(body.code, body.token);
  const { room } = entry;
  const host = () => { if (room.host !== id) throw new GameError('Only the host can do that.'); };
  // A tap made just before the turn changed must not land in the next turn.
  if (['clue', 'pick', 'reveal', 'end'].includes(body.type) && body.turnId !== room.turnId) return { ok: true };
  switch (body.type) {
    case 'ping': entry.touched = Date.now(); return { ok: true };
    case 'sit': room.sit(id, body.team, body.role); break;
    case 'stand': room.stand(id); break;
    case 'shuffle': host(); room.shuffleTeams(); break;
    case 'settings': host(); room.configure(body); break;
    case 'start': host(); room.start(); break;
    case 'lobby': host(); room.toLobby(); break;
    case 'clue': room.giveClue(id, body.word, body.count, body.echo === true); break;
    case 'pick': room.pick(id, body.index); break;
    case 'reveal': room.reveal(id, body.index); break;
    case 'end': room.endTurn(id); break;
    case 'leave':
      room.remove(id);
      entry.tokens.delete(body.token);
      for (const res of entry.streams.get(id) ?? []) res.end();
      break;
    default: throw new HttpError(400, 'Unknown action.');
  }
  broadcast(entry);
  return { ok: true };
}

function stream(req, res, url) {
  const { entry, id } = auth(url.searchParams.get('code'), url.searchParams.get('token'));
  const { room, streams } = entry;
  res.writeHead(200, { ...HEADERS, 'Content-Type': 'text/event-stream',
    'Cache-Control': 'no-cache, no-transform', 'X-Accel-Buffering': 'no' });
  res.write('retry: 1000\n\n');
  if (!streams.has(id)) streams.set(id, new Set());
  streams.get(id).add(res);
  room.players.get(id).online = true;
  broadcast(entry);
  const beat = setInterval(() => res.write(': beat\n\n'), 20_000);
  res.on('close', () => {
    clearInterval(beat);
    const set = streams.get(id);
    set?.delete(res);
    if (set?.size) return;
    streams.delete(id);
    // A refresh reconnects within a second or two, so wait before telling everyone.
    setTimeout(() => {
      const p = room.players.get(id);
      if (!p || streams.has(id)) return;
      p.online = false;
      if (room.host === id) room.passHost();
      broadcast(entry);
    }, 5000).unref();
  });
}

function send(res, status, body, type = 'application/json') {
  res.writeHead(status, { ...HEADERS, 'Content-Type': type,
    'Cache-Control': type === 'font/woff2' ? 'public, max-age=31536000' : 'no-cache' });
  res.end(type === 'application/json' ? JSON.stringify(body) : body);
}

export const server = http.createServer(async (req, res) => {
  try {
    const url = new URL(req.url, 'http://x');
    const path = url.pathname;
    if (req.method === 'POST' && path === '/api/join') return send(res, 200, join(await readJson(req)));
    if (req.method === 'POST' && path === '/api/act') return send(res, 200, act(await readJson(req)));
    if (req.method !== 'GET' && req.method !== 'HEAD') throw new HttpError(405, 'Not allowed.');
    if (path === '/api/events') return stream(req, res, url);
    if (path === '/healthz') return send(res, 200, { ok: true });
    const file = files.get(path === '/' || /^\/r\/[a-z]{5}$/i.test(path) ? '/index.html' : path);
    if (!file) throw new HttpError(404, 'Not found.');
    send(res, 200, file.body, file.type);
  } catch (err) {
    const status = err instanceof HttpError ? err.status : err instanceof GameError ? 409 : 500;
    if (status === 500) console.error(err);
    if (!res.headersSent) send(res, status, { error: status === 500 ? 'Something went wrong.' : err.message });
    else res.end();
  }
});

setInterval(() => {
  for (const [code, e] of rooms) {
    if (!e.streams.size && Date.now() - e.touched > IDLE_MS) { clearTimeout(e.timer); rooms.delete(code); }
  }
}, 60_000).unref();

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  const port = Number(process.env.PORT) || 3000;
  server.listen(port, () => console.log(`Sidelong is running at http://localhost:${port}`));
  for (const sig of ['SIGTERM', 'SIGINT']) process.on(sig, () => process.exit(0));
}
