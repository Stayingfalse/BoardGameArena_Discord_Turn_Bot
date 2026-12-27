"""Codenames tables the bot creates and runs itself, as the room's host.

:class:`CodenamesTables` is the one entry point: anything that wants a table (the
tournament bridge today; a slash command or the dashboard could be next) calls
:meth:`CodenamesTables.open` with a :class:`TableRequest`. The room is watched
like any other, and after every room update the bot also:

- makes the table's players hosts, so they can start games too;
- puts players in the seats of the current line-up, if there is one;
- starts the game once everyone is seated;
- opens the room's next game once the line-up has moved on.

The line-up comes from :meth:`CodenamesMonitor.current_lineup`: the tournament
binding of the channel, else the table's own. Without one, the players pick
seats and start games themselves. Players don't have to be online: once someone
has entered the room, the site keeps their place in it.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from ..database import AsyncDatabase, Database
from . import cards
from .client import CodenamesRoomClient, RoomCreationError, create_room
from .identity import generate_credentials, pick_bot_name
from .links import build_room_url
from .models import CodenamesTable, CodenamesWatch
from .monitor import MATCH_GAME_KEY, CodenamesMonitor
from .state import GameView
from .words import WORDS

LOGGER = logging.getLogger(__name__)

BOARD_SIZE = 25
WORD_LANGUAGE = "en"  # the language of WORDS

RoomCreator = Callable[..., Awaitable[str]]


@dataclass(frozen=True, slots=True)
class TableRequest:
    """What a caller needs to say to get a table."""

    guild_id: str
    # Where the room's card and pings go: a channel or a thread.
    channel_id: str
    requested_by: str
    # Discord users the table is for: invited on the card and made hosts. Empty means
    # everyone who claims a seat is made a host.
    players: tuple[str, ...] = ()
    # Who sits where, for tables outside a tournament, in the bridge's format:
    # {"game": 1, "blue": {"spymaster": id, "operative": id}, "red": {...}}.
    lineup: dict | None = None
    # Return the room already watched in the channel, if any, instead of making another.
    reuse_existing: bool = False


@dataclass(frozen=True, slots=True)
class OpenedTable:
    room_id: str
    # False when an existing room was reused.
    created: bool
    # Whether the bot hosts the room (it doesn't when a player made it).
    hosted: bool

    @property
    def url(self) -> str:
        return build_room_url(self.room_id)


class CodenamesTables:
    def __init__(
        self,
        database: Database,
        monitor: CodenamesMonitor,
        *,
        create_room: RoomCreator = create_room,
        start_delay: float = 20.0,
        next_game_delay: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.db = AsyncDatabase(database)
        self.monitor = monitor
        self.start_delay = start_delay
        self.next_game_delay = next_game_delay
        self._create_room = create_room
        self._clock = clock
        self._channel_locks: dict[str, asyncio.Lock] = {}
        # room -> (what we're waiting to do, since when). A different step restarts the wait.
        self._waiting: dict[str, tuple[tuple, float]] = {}
        self._wakeups: dict[str, asyncio.Task] = {}
        self._used_words: dict[str, set[str]] = {}
        monitor.room_updated_listeners.append(self.on_room_updated)

    async def stop(self) -> None:
        tasks = list(self._wakeups.values())
        self._wakeups.clear()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # ------------------------------------------------------------------
    # Requesting a table
    # ------------------------------------------------------------------

    async def open(self, request: TableRequest) -> OpenedTable:
        """Create a room and start hosting it. Raises :class:`RoomCreationError` if the site won't."""
        async with self._channel_locks.setdefault(request.channel_id, asyncio.Lock()):
            if request.reuse_existing:
                for watch in await self.db.list_codenames_watches_for_guild(request.guild_id):
                    if watch.channel_id == request.channel_id:
                        hosted = await self.db.get_codenames_table(watch.room_id) is not None
                        return OpenedTable(watch.room_id, created=False, hosted=hosted)

            credentials, bot_name = generate_credentials(), pick_bot_name(self.monitor.bot_names)
            room_id = await self._create_room(credentials=credentials, bot_name=bot_name)
            room = await self.db.get_or_create_codenames_room(
                room_id, bot_credentials=credentials, bot_name=bot_name
            )
            if room.bot_credentials != credentials:
                raise RoomCreationError(f"the site reused room ID {room_id}")
            await self.db.add_codenames_table(
                CodenamesTable(
                    room_id=room_id,
                    guild_id=request.guild_id,
                    channel_id=request.channel_id,
                    requested_by=request.requested_by,
                    players=list(request.players),
                    lineup=request.lineup,
                )
            )
            watch, _ = await self.monitor.watch_room(
                room_id,
                guild_id=request.guild_id,
                channel_id=request.channel_id,
                created_by_discord_user_id=request.requested_by,
            )
            if request.players:
                await self.db.add_codenames_watch_members(watch.watch_id, list(request.players))
                await self.monitor.refresh_room(room_id)
        LOGGER.info("Codenames room %s: created for channel %s", room_id, request.channel_id)
        return OpenedTable(room_id, created=True, hosted=True)

    # ------------------------------------------------------------------
    # Running a table
    # ------------------------------------------------------------------

    async def on_room_updated(self, room_id: str, view: GameView, links: dict[str, str]) -> None:
        """Do the host's next step, if any. Each step changes the room, which calls this again."""
        table = await self.db.get_codenames_table(room_id)
        client = self.monitor.client_for(room_id)
        if table is None or client is None or view.bot_player_id not in view.host_ids:
            return
        self._used_words.setdefault(room_id, set()).update(card.word.upper() for card in view.board)
        watch = await self._table_watch(table)
        if watch is None:
            return
        lineup = await self.monitor.current_lineup(watch)
        await self._promote_players(client, table, view, links, lineup)

        if view.phase == "in_progress" or lineup is None:
            self._waiting.pop(room_id, None)
        elif view.phase == "lobby":
            await self._prepare_game(client, room_id, view, links, lineup)
        elif await self._next_game_wanted(watch, view, lineup):
            if self._waited(room_id, ("next", view.match_id, lineup.key), self.next_game_delay):
                LOGGER.info("Codenames room %s: opening the next game", room_id)
                await client.play_again()

    async def _table_watch(self, table: CodenamesTable) -> CodenamesWatch | None:
        for watch in await self.db.list_codenames_watches(table.room_id):
            if watch.channel_id == table.channel_id:
                return watch
        return None

    async def _promote_players(
        self,
        client: CodenamesRoomClient,
        table: CodenamesTable,
        view: GameView,
        links: dict[str, str],
        lineup: cards.Lineup | None,
    ) -> None:
        binding = await self.db.get_codenames_binding(table.channel_id)
        # The tournament's list wins: players can be swapped while a round runs.
        invited = set(binding.players if binding is not None else table.players)
        if lineup is not None:
            invited.update(user_id for _, _, user_id in lineup.seats)
        for player_id, user_id in links.items():
            if player_id in view.player_names and player_id not in view.host_ids and (not invited or user_id in invited):
                await client.make_host(player_id)

    async def _prepare_game(
        self, client: CodenamesRoomClient, room_id: str, view: GameView, links: dict[str, str], lineup: cards.Lineup
    ) -> None:
        moves, removals = plan_seats(view, lineup, links)
        if moves or removals:
            self._waiting.pop(room_id, None)
            if view.teams_locked:
                await client.unlock_teams()  # nobody can be moved while teams are locked
            for player_id in removals:
                await client.leave_team(player_id)
            for team, role, player_id in moves:
                await client.join_team(team, role, player_id)
            return
        if not cards.lineup_ready(view, lineup, links):
            self._waiting.pop(room_id, None)  # someone hasn't entered the room yet
            return
        if view.word_language not in (None, WORD_LANGUAGE):
            return  # we only have English words: the players start this one
        if self._waited(room_id, ("start", view.match_id, lineup.key), self.start_delay):
            LOGGER.info("Codenames room %s: starting game %s", room_id, lineup.game)
            await client.start_match(self._pick_words(room_id))

    async def _next_game_wanted(self, watch: CodenamesWatch, view: GameView, lineup: cards.Lineup) -> bool:
        """Whether *lineup* is for a game after the finished one on the table."""
        game = await self.db.get_latest_codenames_game(watch.watch_id)
        if game is None or game.match_id != view.match_id or game.lifecycle_state != "finished":
            return False  # the result isn't recorded yet: moving on now could lose it
        if await self.db.get_codenames_binding(watch.channel_id) is not None:
            return True  # a tournament's line-up is only current once it has handled the result
        return game.state.get(MATCH_GAME_KEY) != lineup.game

    def _waited(self, room_id: str, step: tuple, delay: float) -> bool:
        """Whether *step* has been due for *delay* seconds. If not, look again when it has.

        When it has, the wait starts over, so a step the server ignored is retried."""
        now = self._clock()
        current = self._waiting.get(room_id)
        if current is None or current[0] != step:
            current = (step, now)
            self._waiting[room_id] = current
        left = current[1] + delay - now
        if left <= 0:
            self._waiting[room_id] = (step, now)
        self._wake_later(room_id, left if left > 0 else max(delay, 5.0))
        return left <= 0

    def _wake_later(self, room_id: str, delay: float) -> None:
        previous = self._wakeups.get(room_id)
        if previous is not None:
            previous.cancel()

        async def wake() -> None:
            await asyncio.sleep(delay)
            self._wakeups.pop(room_id, None)
            await self.monitor.refresh_room(room_id)

        self._wakeups[room_id] = asyncio.create_task(wake(), name=f"codenames-table-{room_id}")

    # ------------------------------------------------------------------
    # Words
    # ------------------------------------------------------------------

    def _pick_words(self, room_id: str) -> list[str]:
        """25 words this room hasn't had yet, as far as we remember."""
        used = self._used_words.setdefault(room_id, set())
        fresh = [word for word in WORDS if word not in used]
        if len(fresh) < BOARD_SIZE:
            used.clear()
            fresh = list(WORDS)
        return random.sample(fresh, BOARD_SIZE)


def plan_seats(
    view: GameView, lineup: cards.Lineup, links: dict[str, str]
) -> tuple[list[tuple[str, str, str]], list[str]]:
    """What to change so everyone sits where *lineup* says: ``(team, role, player ID)``
    moves, and player IDs to take off the teams.

    Someone in the room on two devices only needs one of them seated, but none may sit
    elsewhere. A seated stranger may be an expected player we haven't recognised, so
    they are left alone until every expected player is accounted for."""
    seat_of = {pid: (team, role) for team, roles in view.rosters.items() for role, ids in roles.items() for pid in ids}
    devices: dict[str, list[str]] = {}
    for player_id, user_id in links.items():
        if player_id in view.player_names and player_id != view.bot_player_id:
            devices.setdefault(user_id, []).append(player_id)

    moves: list[tuple[str, str, str]] = []
    expected = set()
    for team, role, user_id in lineup.seats:
        expected.add(user_id)
        own = devices.get(user_id, [])
        elsewhere = [pid for pid in own if seat_of.get(pid, (team, role)) != (team, role)]
        if not elsewhere and own and not any(pid in seat_of for pid in own):
            elsewhere = [next((pid for pid in own if pid in view.connected_ids), own[0])]
        moves += [(team, role, pid) for pid in elsewhere]

    everyone_known = all(user_id in devices for user_id in expected)
    removals = [
        pid for pid in seat_of if (links[pid] not in expected if pid in links else everyone_known)
    ]
    return moves, removals
