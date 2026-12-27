# Codenames (codenames.game) socket protocol notes

Captured 2026-10-11 from a live room by joining as a spectator and recording a
full game (lobby → clues/guesses → assassin). Basis for a Codenames provider.

## Transport

- Socket.IO v4 (`EIO=4`), websocket transport, built on **boardgame.io** with a
  custom lobby layer.
- Lobby: `https://server-discord.gke.codenames.game` (default path `/socket.io`).
- Namespace: `/cno2` (classic). `/cnduet` is Duet; the server sends
  `wrongNamespace(<name>)` if we guess wrong.
- Room link: `https://codenames.game/r/<roomID>` e.g. `juzaf-hitos`.
- Client sends `sync-check` every ~5s; Engine.IO ping interval 10s.

## Joining a room

1. Connect to the lobby, namespace `/cno2`.
2. Generate our own credentials string (site uses three 8-letter CV words,
   e.g. `luzizobo-hutizaju-nalifamu`). **Persist it per room** - reusing it
   reclaims the same seat instead of adding a new player.
3. Emit `sync("default", null, <creds>, {playerName, playerImage: null,
   playerLocale: "en", roomID, credentials: <creds>})`.
   - `credentials: null` → `sync-error` "404 not found".
4. Lobby replies `updateServerURL("https://server-discord.gke.codenames.game/0")`.
   Reconnect to that origin with Socket.IO path `/0/socket.io` and repeat step 3.
5. Shard replies `createdMatch(roomID, matchID, playerID, creds, serverURL)`.
   Emit `sync(matchID, playerID, creds, {...same info...})`.
6. Shard replies `sync(matchID, {state, log, filteredMetadata, initialState,
   serverURL, servertime, gameName, setupData})` then
   `matchData(matchID, players, ...)`.

Joining does **not** put us on a team: we stay a spectator. Display names are
sanitised (brackets stripped: `Turn-Bot (spectator)` → `Turn-Bot spectator`).

A seat keeps the name it was created with: rejoining with the same
credentials but a different `playerName` does not rename it. So the bot's name
for a room is fixed when it first joins, and stored with its credentials.

## Incoming events

| event | args | meaning |
|---|---|---|
| `sync` | `matchID, {state, log, filteredMetadata, ...}` | full state |
| `patch` | `matchID, prevStateID, stateID, jsonPatchOps[], logEntries[], servertime` | RFC 6902 diff on state |
| `update` | `matchID, state, log` | full replacement (boardgame.io) |
| `matchData` | `matchID, players[], ...` | roster: `{id, name, isHost, isConnected}` |
| `sync-error` | `{matchID, error}` | bad match/creds |
| `room-timeout` | `{matchID}` | room expired |
| `updateServerURL` | `url` | move to shard |
| `playNextMatch` | `...` | host started a new game in same room |

If a `patch`'s `prevStateID` doesn't match ours, re-emit `sync`.

## State (`state.G`)

- `teams.{red,blue}.{spymasters,operatives}` → `{"p#<playerID>": true}`.
  Names come from `matchData` / `filteredMetadata` by id.
- `activeTeam`: `red`/`blue`/null. `activeRole`: `spymasters`/`operatives`/null.
- `startingTeam`, `guessLimit` (-1 after `endGuessing`), `cardsDealed`.
- `grid[25]`: `{word, color, revealed, tips}`. **`color` is null until
  revealed** for spectators - the bot never sees the key.
- `coverCards[]`: `{color, location: redDeck|blueDeck|...|grid}`; remaining per
  team = cover cards of that colour not yet `location == "grid"`.
- `gameover`: `{team: "blue", reason: "assassin" | ...}` (also `ctx.gameover`).
- `ctx.phase`: `lobby` → `game` → null (game over).

## Turn rules (what to ping)

- `activeRole == "spymasters"` → ping the spymaster(s) of `activeTeam`.
- `activeRole == "operatives"` → ping all operatives of `activeTeam`.
- Ping only when `(activeTeam, activeRole)` changes; guesses within a turn
  (`guessCard`, `tipCard`) don't change it.
- Clue word/number and giver come from the patch log entry:
  `action.payload.type == "giveClue"`, `args[0] == {word, number}`,
  `metadata.playerName`.

## Move names seen

`joinTeam`, `leaveTeam`, `startMatch`, `giveClue`, `tipCard` (operative
marks a card, no turn change), `guessCard`, `endGuessing`, plus framework
`endTurn`/`endPhase`.

## Play again (next game in the same room)

Observed after "Play next game": the room keeps its `roomID` but gets a **new
`matchID`** (`Y1L4zY59RZO` → `QuVMIPSqNpU`), starting at `_stateID` 0 in
phase `lobby`.

- Player IDs and names carry over, and our seat (same credentials) is kept, so
  per-room Discord↔player links survive a rematch.
- Teams carry over, but everyone becomes an operative of their old team;
  spymasters are empty until people choose roles again.
- Key watches by `roomID`; treat `matchID` as "current game in the room".
- On `playNextMatch`, re-emit `sync` for the new match. As a fallback, a fresh
  `sync("default", ...)` with the room's stored credentials resolves straight
  to the current match.

## Hosting a room

Tried against the live server on 2026-12-27.

- **Creating:** in the lobby, emit `sync("default", null, <creds>, {playerName,
  playerImage, playerLocale, credentials})` **without a `roomID`**. The answer is
  `createdMatch(roomID, matchID, "0", creds, serverURL, "cno2")`. The creator is
  player 0 and has `isHost: true` in `matchData`. Reconnecting with the same
  credentials gives the host seat back.
- **Moves:** `update({type: "MAKE_MOVE", payload: {type, args, playerID,
  credentials}}, stateID, matchID, playerID)`.

| Move | Args | Notes |
|---|---|---|
| `joinTeam` | `team, role, playerID` | Seats another player when `playerID` is given. Works for players who are offline and during a game. Ignored while teams are locked |
| `leaveTeam` | `playerID` | Makes them a spectator |
| `setLockTeams` | `bool` | |
| `startMatch` | `[{word, packName}, …]` | The client supplies the words (25 or more); the server picks the key |

- **Other events:** `updatePlayer(matchID, ownPlayerID, creds, {playerID,
  isHost: true})` makes someone a host; the server ignores it from a non-host.
  `playAgain(matchID, playerID, creds)` opens the room's next game; the server
  ignores it from a non-host, or for a match that already has a successor.
- **`setupData(matchID, {gameName, setupData})`** is broadcast when a host changes
  the settings (`wordLanguage`, packs, timer).
- Hosts stay hosts after "play again", and offline players are carried over with
  their player IDs.
- Moves are **not** limited to hosts by the server (`joinTeam` for others,
  `setLockTeams` and `startMatch` all worked from a non-host); the site only
  hides the buttons. So locking teams deters, but doesn't prevent, seat changes.
