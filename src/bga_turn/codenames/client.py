"""Socket.IO connection to one codenames.game room, as a spectator (and sometimes its host).

Join flow (see ``docs/codenames-protocol.md``): connect to the lobby, emit
``sync("default", ...)`` with our room ID and credentials; the lobby answers
``updateServerURL`` with the game server holding the room, where the same
``sync`` yields ``createdMatch`` (match ID and our seat) and then the state.

Every (re)connect starts from the lobby with ``"default"``. That one path
resolves the current match after a restart, a dropped connection or a "play
again", so there is no separate recovery logic.

:func:`create_room` makes a new room. Whoever creates a room is its host, so a
client that joins it with the same credentials can use the host actions
(:meth:`CodenamesRoomClient.join_team` and friends). Every action is
fire-and-forget: the server answers an accepted one with a state change and
ignores the rest, so callers check the next :class:`GameView`.
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
from collections.abc import Awaitable, Callable
from urllib.parse import urlparse

import aiohttp
import socketio

from .state import GameView, MatchTracker

log = logging.getLogger(__name__)

LOBBY_URL = "https://server-discord.gke.codenames.game"
NAMESPACE = "/cno2"  # classic Codenames; Duet is "/cnduet"

# Why a room connection ended for good.
CLOSE_STOPPED = "stopped"
CLOSE_UNSUPPORTED = "unsupported"
CLOSE_FAILED = "failed"

ViewCallback = Callable[[GameView], Awaitable[None]]
ClosedCallback = Callable[[str], Awaitable[None]]


class RoomCreationError(Exception):
    """codenames.game didn't give us a new room."""


def _new_socket(http: aiohttp.ClientSession) -> socketio.AsyncClient:
    proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    return socketio.AsyncClient(
        reconnection=False,
        http_session=http,
        websocket_extra_options={"proxy": proxy} if proxy else {},
    )


async def _connect_socket(sio: socketio.AsyncClient, server_url: str) -> None:
    parsed = urlparse(server_url)
    await sio.connect(
        f"{parsed.scheme}://{parsed.netloc}",
        namespaces=[NAMESPACE],
        transports=["websocket"],
        socketio_path=f"{parsed.path.rstrip('/')}/socket.io",
    )


async def create_room(
    *, credentials: str, bot_name: str, lobby_url: str = LOBBY_URL, locale: str = "en", timeout: float = 8.0
) -> str:
    """Create a classic Codenames room hosted by *credentials* and return its room ID.

    A ``sync`` for the "default" match without a room ID makes the lobby create
    one. The connection is closed again straight away: the room stays, and
    joining it with the same credentials gives the host seat back.
    """
    created: asyncio.Future[str] = asyncio.get_running_loop().create_future()
    info = {"playerName": bot_name, "playerImage": None, "playerLocale": locale, "credentials": credentials}

    async def run() -> str:
        async with aiohttp.ClientSession(trust_env=True) as http:
            sio = _new_socket(http)

            async def on_connect() -> None:
                await sio.emit("sync", ("default", None, credentials, info), namespace=NAMESPACE)

            async def on_created(room_id, *_args) -> None:
                if not created.done():
                    created.set_result(str(room_id))

            async def on_error(*args) -> None:
                if not created.done():
                    created.set_exception(RoomCreationError(f"the server refused: {args}"))

            sio.on("connect", namespace=NAMESPACE, handler=on_connect)
            sio.on("createdMatch", namespace=NAMESPACE, handler=on_created)
            sio.on("sync-error", namespace=NAMESPACE, handler=on_error)
            try:
                await _connect_socket(sio, lobby_url)
                return await created
            finally:
                if sio.connected:
                    await sio.disconnect()

    try:
        return await asyncio.wait_for(run(), timeout=timeout)
    except asyncio.TimeoutError as error:
        raise RoomCreationError("no answer from codenames.game") from error
    except (socketio.exceptions.SocketIOError, aiohttp.ClientError, OSError) as error:
        raise RoomCreationError(f"connection failed: {error}") from error


class CodenamesRoomClient:
    """Keeps one room connection alive and reports every state change."""

    def __init__(
        self,
        room_id: str,
        *,
        credentials: str,
        bot_name: str,
        on_view: ViewCallback,
        on_closed: ClosedCallback | None = None,
        lobby_url: str = LOBBY_URL,
        locale: str = "en",
        join_timeout: float = 30.0,
        room_timeout_delay: float = 60.0,
        max_failures: int = 8,
        backoff_base: float = 2.0,
        backoff_max: float = 300.0,
    ) -> None:
        self.room_id = room_id
        self.credentials = credentials
        self.bot_name = bot_name
        self.lobby_url = lobby_url.rstrip("/")
        self.locale = locale
        self.join_timeout = join_timeout
        self.room_timeout_delay = room_timeout_delay
        self._room_timed_out = False
        self.max_failures = max_failures
        self.backoff_base = backoff_base
        self.backoff_max = backoff_max
        self._on_view = on_view
        self._on_closed = on_closed
        self.tracker: MatchTracker | None = None
        self.player_id: str | None = None
        self._server_url = self.lobby_url
        self._move_to: str | None = None
        self._close_reason: str | None = None
        self._stopping = asyncio.Event()
        self._joined = asyncio.Event()
        self._connection_ended = asyncio.Event()
        self._sio: socketio.AsyncClient | None = None
        self._task: asyncio.Task | None = None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self) -> asyncio.Task:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self.run(), name=f"codenames-room-{self.room_id}")
        return self._task

    async def stop(self) -> None:
        self._close(CLOSE_STOPPED)
        if self._task is not None and self._task is not asyncio.current_task():
            await asyncio.gather(self._task, return_exceptions=True)

    async def run(self) -> None:
        failures = 0
        try:
            while self._close_reason is None:
                joined = await self._run_connection()
                if self._close_reason is not None:
                    break
                if self._move_to is not None:
                    # Lobby redirect to the room's game server: go straight there.
                    self._server_url, self._move_to = self._move_to, None
                    continue
                self._server_url = self.lobby_url
                if self._room_timed_out:
                    # The server put the idle room to sleep; it still exists. Rejoin shortly,
                    # which wakes it and resumes the game (the site's own client does the same).
                    self._room_timed_out = False
                    failures = 0
                    delay = self.room_timeout_delay
                else:
                    failures = 0 if joined else failures + 1
                    if failures >= self.max_failures:
                        self._close_reason = CLOSE_FAILED
                        break
                    delay = min(self.backoff_max, self.backoff_base * 2 ** max(failures - 1, 0))
                    delay *= 0.5 + random.random()
                log.info("Codenames room %s: reconnecting in %.0fs", self.room_id, delay)
                try:
                    await asyncio.wait_for(self._stopping.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass
        finally:
            reason = self._close_reason or CLOSE_STOPPED
            log.info("Codenames room %s: closed (%s)", self.room_id, reason)
            if self._on_closed is not None:
                await self._on_closed(reason)

    def _close(self, reason: str) -> None:
        self._close_reason = self._close_reason or reason
        self._stopping.set()
        self._connection_ended.set()

    async def _run_connection(self) -> bool:
        """Connect once and stay until the connection ends; return whether we got into the room."""
        self._joined.clear()
        self._connection_ended.clear()
        async with aiohttp.ClientSession(trust_env=True) as http:
            sio = _new_socket(http)
            self._sio = sio
            self._register_handlers(sio)
            try:
                await _connect_socket(sio, self._server_url)
                try:
                    await asyncio.wait_for(self._joined.wait(), timeout=self.join_timeout)
                except asyncio.TimeoutError:
                    if self._move_to is None:
                        log.warning("Codenames room %s: no state from %s", self.room_id, self._server_url)
                        return False
                if self._move_to is None:
                    await self._connection_ended.wait()
                return self._joined.is_set()
            except (socketio.exceptions.ConnectionError, aiohttp.ClientError, OSError) as error:
                log.warning("Codenames room %s: connection to %s failed: %s", self.room_id, self._server_url, error)
                return False
            finally:
                self._sio = None
                if sio.connected:
                    await sio.disconnect()

    # ------------------------------------------------------------------
    # Host actions: only work while the bot is a host of the room
    # ------------------------------------------------------------------

    async def join_team(self, team: str, role: str, player_id: str) -> bool:
        """Put a player in a seat, taking them out of any other."""
        return await self._move("joinTeam", team, role, player_id)

    async def leave_team(self, player_id: str) -> bool:
        """Make a player a spectator."""
        return await self._move("leaveTeam", player_id)

    async def unlock_teams(self) -> bool:
        return await self._move("setLockTeams", False)

    async def start_match(self, words: list[str]) -> bool:
        """Deal the cards. The server picks the key; the client supplies the 25 words."""
        return await self._move("startMatch", [{"word": word, "packName": "classic"} for word in words])

    async def make_host(self, player_id: str) -> bool:
        """Make a player a host too. Hosts stay hosts in the room's next games."""
        return await self._send("updatePlayer", self.credentials, {"playerID": player_id, "isHost": True})

    async def play_again(self) -> bool:
        """Open the room's next game. The server ignores it if the room already moved on."""
        return await self._send("playAgain", self.credentials)

    async def _move(self, move: str, *args) -> bool:
        if self.tracker is None:
            return False
        payload = {"type": move, "args": list(args), "playerID": self.player_id, "credentials": self.credentials}
        action = {"type": "MAKE_MOVE", "payload": payload}
        return await self._emit_in_match("update", (action, self.tracker.state_id, self.tracker.match_id, self.player_id))

    async def _send(self, event: str, *args) -> bool:
        if self.tracker is None:
            return False
        return await self._emit_in_match(event, (self.tracker.match_id, self.player_id, *args))

    async def _emit_in_match(self, event: str, args: tuple) -> bool:
        """Send if we are in the room right now; ``False`` when we aren't."""
        in_room = self._sio is not None and self._joined.is_set() and self._move_to is None
        if not in_room or self.player_id is None or self.tracker is None or self.tracker.state is None:
            return False
        try:
            await self._sio.emit(event, args, namespace=NAMESPACE)
        except (socketio.exceptions.SocketIOError, aiohttp.ClientError, OSError) as error:
            log.warning("Codenames room %s: could not send %s: %s", self.room_id, event, error)
            return False
        return True

    # ------------------------------------------------------------------
    # Socket events
    # ------------------------------------------------------------------

    def _register_handlers(self, sio: socketio.AsyncClient) -> None:
        sio.on("connect", namespace=NAMESPACE, handler=self._on_connect)
        sio.on("disconnect", namespace=NAMESPACE, handler=self._on_disconnect)
        sio.on("*", namespace=NAMESPACE, handler=self._on_event)

    async def _on_connect(self) -> None:
        await self._request_sync("default", None)

    async def _on_disconnect(self, *_args) -> None:
        self._connection_ended.set()

    async def _request_sync(self, match_id: str, player_id: str | None) -> None:
        if self._sio is None:
            return
        info = {
            "playerName": self.bot_name,
            "playerImage": None,
            "playerLocale": self.locale,
            "roomID": self.room_id,
            "credentials": self.credentials,
        }
        await self._sio.emit("sync", (match_id, player_id, self.credentials, info), namespace=NAMESPACE)

    def _redirect(self, server_url: str | None) -> bool:
        """Leave this connection for *server_url* if it is another server."""
        if not server_url or server_url.rstrip("/") == self._server_url.rstrip("/"):
            return False
        self._move_to = server_url.rstrip("/")
        self._connection_ended.set()
        self._joined.set()
        return True

    async def _on_event(self, event: str, *args) -> None:
        try:
            await self._handle_event(event, args)
        except Exception:
            log.exception("Codenames room %s: error handling %r", self.room_id, event)

    async def _handle_event(self, event: str, args: tuple) -> None:
        if event == "updateServerURL":
            self._redirect(args[0] if args else None)
        elif event == "createdMatch":
            _room, match_id, player_id, _creds, server_url = (list(args) + [None] * 5)[:5]
            if self._redirect(server_url):
                return
            self.player_id = str(player_id) if player_id is not None else None
            if self.tracker is None or self.tracker.match_id != match_id:
                self.tracker = MatchTracker(str(match_id), bot_player_id=self.player_id)
            else:
                self.tracker.bot_player_id = self.player_id
            await self._request_sync(str(match_id), self.player_id)
        elif event == "sync":
            match_id, payload = args[0], args[1] if len(args) > 1 else {}
            if self.tracker is None or self.tracker.match_id != match_id:
                return
            if self._redirect((payload or {}).get("serverURL")):
                return
            self.tracker.apply_sync(payload or {})
            self._joined.set()
            await self._emit_view()
        elif event == "patch":
            match_id, prev_id, state_id, operations, log_entries = (list(args) + [None] * 5)[:5]
            if self.tracker is None or self.tracker.match_id != match_id:
                return
            if self.tracker.apply_patch(prev_id, state_id, operations or [], log_entries or []):
                await self._emit_view()
            else:
                log.info("Codenames room %s: state out of step, resyncing", self.room_id)
                await self._request_sync(self.tracker.match_id, self.player_id)
        elif event == "update":
            # Full state push (boardgame.io); resync to get log and metadata too.
            if self.tracker is not None and args and args[0] == self.tracker.match_id:
                await self._request_sync(self.tracker.match_id, self.player_id)
        elif event == "matchData":
            if self.tracker is not None and args and args[0] == self.tracker.match_id:
                self.tracker.apply_match_data(args[1] if len(args) > 1 else [])
                await self._emit_view()
        elif event == "setupData":
            if self.tracker is not None and len(args) > 1 and args[0] == self.tracker.match_id:
                self.tracker.apply_setup_data((args[1] or {}).get("setupData"))
                await self._emit_view()
        elif event == "playNextMatch":
            # "Play again": the room has a new match. Resolve it from the room.
            await self._request_sync("default", None)
        elif event == "room-timeout":
            # Not the end of the room: the server disconnects clients from an idle
            # room. Drop this connection and rejoin after a pause.
            log.info("Codenames room %s: room went idle on the server, rejoining later", self.room_id)
            self._room_timed_out = True
            self._connection_ended.set()
        elif event == "wrongNamespace":
            # The room runs another game (Duet), which isn't supported yet.
            self._close(CLOSE_UNSUPPORTED)
        elif event == "sync-error":
            error = args[0] if args else {}
            log.warning("Codenames room %s: sync error %s", self.room_id, error)
            self._connection_ended.set()

    async def _emit_view(self) -> None:
        view = self.tracker.view() if self.tracker is not None else None
        if view is not None:
            await self._on_view(view)
