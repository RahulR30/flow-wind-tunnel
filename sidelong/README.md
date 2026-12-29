# Sidelong

A real-time, two-team word association game for four or more friends, each on their own device.
It is an original game: the name, artwork, word list and code were made for this project.

## Run it

Needs Node 20 or newer. There is nothing to install.

```bash
npm start
```

Open http://localhost:3000. Every browser tab is a separate player, so you can try a full game alone with four tabs.
Run the rules tests with `npm test`.

## Host it

The game needs a host that runs a Node process continuously. Static hosts such as GitHub Pages will not work.

- **Any Node host:** start command `npm start`; it listens on `PORT` (default 3000). If this folder is inside a larger
  repository, set the host's root directory to `sidelong`. Health check path: `/healthz`.
- **Docker:** `docker build -t sidelong . && docker run -p 3000:3000 sidelong`
- **Behind your own proxy:** turn off response buffering for `/api/events`, and serve over HTTPS.

Rooms live in memory. Run **one instance only**, and expect a restart or deploy to end games in progress.

## Rules

- 24 words: 8 for the opening team, 7 for the other, 7 quiet, 2 static.
- The guide sees the key and gives a one-word clue and a number. Seekers may open up to that number plus one.
- A quiet or rival word ends the turn. A static word loses the round, or gives rivals a free word on the softer setting.
- Echo: once per round, a guide can swap the number for unlimited guesses.
- First team with all of its words open wins.

## Change it

- `words.js`: the word list
- `public/style.css`: colours are the variables at the top
- `game.js`: rules; `server.js`: rooms and live updates; `public/app.js`: interface

The Figtree typeface is included under the SIL Open Font License (`public/FIGTREE-LICENSE.txt`).
