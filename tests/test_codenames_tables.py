from __future__ import annotations

import asyncio
import dataclasses

import pytest
from test_codenames_monitor import CHANNEL, GUILD, FakeBot, FakeChannel, PassThroughLimiter

from bga_turn.codenames import cards
from bga_turn.codenames.client import RoomCreationError
from bga_turn.codenames.models import CodenamesTable
from bga_turn.codenames.monitor import CodenamesMonitor
from bga_turn.codenames.state import ROLES, TEAMS, BoardCard, GameView
from bga_turn.codenames.tables import CodenamesTables, TableRequest, plan_seats
from bga_turn.codenames.words import WORDS

PLAYERS = ("111", "222", "333", "444")
NAMES = {"1": "Ann", "2": "Ben", "3": "Cat", "4": "Dan"}
USER = dict(zip(NAMES, PLAYERS, strict=True))  # seat -> Discord user
GAME_1 = {
    "game": 1,
    "blue": {"spymaster": "111", "operative": "222"},
    "red": {"spymaster": "333", "operative": "444"},
}
GAME_2 = {
    "game": 2,
    "blue": {"spymaster": "222", "operative": "111"},
    "red": {"spymaster": "444", "operative": "333"},
}
START_DELAY, NEXT_DELAY = 20.0, 60.0


def _rosters(blue=("", ""), red=("", "")) -> dict:
    """Space-separated seats: ``(spymasters, operatives)`` per team."""
    return {team: {role: ids.split() for role, ids in zip(ROLES, seats, strict=True)}
            for team, seats in (("red", red), ("blue", blue))}


def _view(phase="lobby", *, rosters=None, names=None, hosts=("0",), **kwargs) -> GameView:
    return GameView(
        match_id="m1", phase=phase, active_team=None, active_role=None, rosters=rosters or _rosters(),
        player_names={"0": "🤖 Bot", **(NAMES if names is None else names)}, remaining={"red": 9, "blue": 8},
        starting_team=None, clue=None, last_guess=None, guesses_left=None, winner_team=None, finish_reason=None,
        bot_player_id="0", host_ids=list(hosts), **kwargs,
    )


class FakeRoom:
    """The server's side of one room: applies host actions as codenames.game does."""

    instances: list["FakeRoom"] = []

    def __init__(self, room_id, *, credentials, bot_name, on_view, on_closed) -> None:
        self.room_id, self.credentials, self.bot_name = room_id, credentials, bot_name
        self.view = _view(names={}, word_language="en")
        self.actions: list[tuple] = []
        self.deaf = False  # the server ignores what we send
        FakeRoom.instances.append(self)

    def start(self):
        pass

    async def stop(self):
        pass

    def _act(self, *action) -> bool:
        self.actions.append(action)
        return not self.deaf

    async def join_team(self, team, role, pid):
        if self._act("join", team, role, pid) and not self.view.teams_locked:
            self._unseat(pid)
            self.view.rosters[team][role].append(pid)
        return True

    async def leave_team(self, pid):
        if self._act("leave", pid) and not self.view.teams_locked:
            self._unseat(pid)
        return True

    async def unlock_teams(self):
        self._act("unlock")
        self.view.teams_locked = False
        return True

    async def make_host(self, pid):
        if self._act("host", pid):
            self.view.host_ids.append(pid)
        return True

    async def start_match(self, words):
        if self._act("start", words):
            self.view.phase = "in_progress"
            self.view.board = tuple(BoardCard(word, None, False) for word in words)
        return True

    async def play_again(self):
        if self._act("again"):
            everyone = {t: [p for ids in self.view.rosters[t].values() for p in ids] for t in TEAMS}
            self.view = dataclasses.replace(
                self.view, match_id=self.view.match_id + "'", phase="lobby", winner_team=None, finish_reason=None,
                board=(), rosters={t: {"spymasters": [], "operatives": everyone[t]} for t in TEAMS},
            )
        return True

    def _unseat(self, pid):
        for team in TEAMS:
            for role in ROLES:
                self.view.rosters[team][role] = [p for p in self.view.rosters[team][role] if p != pid]

    def did(self, name) -> list[tuple]:
        return [a for a in self.actions if a[0] == name]


class Setup:
    def __init__(self, database) -> None:
        FakeRoom.instances.clear()
        self.db = database
        self.now = 1000.0
        self.created: list[dict] = []
        self.channel = FakeChannel(CHANNEL)
        self.monitor = CodenamesMonitor(
            FakeBot(self.channel), database, update_delay=0, client_factory=FakeRoom, rate_limiter=PassThroughLimiter()
        )
        self.tables = CodenamesTables(
            database, self.monitor, create_room=self.create_room, start_delay=START_DELAY,
            next_game_delay=NEXT_DELAY, clock=lambda: self.now,
        )

    async def create_room(self, *, credentials, bot_name):
        await asyncio.sleep(0)
        self.created.append({"credentials": credentials, "bot_name": bot_name})
        return f"room-{len(self.created)}"

    async def open(self, **kwargs):
        request = {"guild_id": GUILD, "channel_id": str(CHANNEL), "requested_by": "999", "players": PLAYERS, **kwargs}
        return await self.tables.open(TableRequest(**request))

    def bind(self, lineup):
        self.db.upsert_codenames_binding(
            str(CHANNEL), guild_id=GUILD, external_ref="R1M1", players=list(PLAYERS),
            player_names={USER[s]: n for s, n in NAMES.items()}, lineup=lineup,
        )

    def everyone_enters(self, room: FakeRoom, seats=NAMES) -> None:
        room.view.player_names.update({s: NAMES[s] for s in seats})
        self.db.update_codenames_player_names(room.room_id, {s: NAMES[s] for s in seats})
        for seat in seats:
            self.db.claim_codenames_player(room.room_id, seat, USER[seat])

    async def update(self, room: FakeRoom, times=1) -> None:
        for _ in range(times):
            self.monitor._views[room.room_id] = room.view
            await self.monitor.update_room(room.room_id)


@pytest.fixture
async def env(database):
    setup = Setup(database)
    yield setup
    await setup.tables.stop()
    await setup.monitor.stop()


async def _start_game_1(env, **kwargs) -> FakeRoom:
    await env.open(**kwargs)
    [room] = FakeRoom.instances
    env.everyone_enters(room)
    await env.update(room, 2)
    env.now += START_DELAY
    await env.update(room, 2)
    assert room.view.phase == "in_progress"
    return room


def _finish(room: FakeRoom) -> None:
    room.view.phase, room.view.winner_team, room.view.finish_reason = "finished", "blue", "assassin"


# ----------------------------------------------------------------------
# Requesting a table
# ----------------------------------------------------------------------


async def test_opening_a_table_creates_a_room_and_joins_it_with_the_hosts_credentials(env):
    table = await env.open()
    assert (table.room_id, table.url, table.created, table.hosted) == (
        "room-1", "https://codenames.game/r/room-1", True, True
    )
    [room] = FakeRoom.instances
    assert (room.credentials, room.bot_name) == (env.created[0]["credentials"], env.created[0]["bot_name"])
    assert env.db.get_codenames_table("room-1").players == list(PLAYERS)
    [watch] = env.db.list_codenames_watches("room-1")
    assert set(env.db.list_codenames_watch_members(watch.watch_id)) == set(PLAYERS)


async def test_reuse_existing_makes_one_room_even_for_simultaneous_requests(env):
    first, second = await asyncio.gather(env.open(reuse_existing=True), env.open(reuse_existing=True))
    assert len(env.created) == 1
    assert (first.created, second.created) == (True, False) and first.room_id == second.room_id


async def test_reuse_existing_keeps_a_room_a_player_posted(env):
    await env.monitor.watch_room("theirs", guild_id=GUILD, channel_id=str(CHANNEL), created_by_discord_user_id="111")
    table = await env.open(reuse_existing=True)
    assert (table.room_id, table.created, table.hosted) == ("theirs", False, False)
    assert env.created == []


async def test_a_failed_creation_leaves_nothing_behind(env):
    async def refuse(**_):
        raise RoomCreationError("no answer")

    env.tables._create_room = refuse
    with pytest.raises(RoomCreationError):
        await env.open()
    assert env.db.list_codenames_watches() == []


# ----------------------------------------------------------------------
# Hosting
# ----------------------------------------------------------------------


async def test_known_players_become_hosts_and_strangers_do_not(env):
    await env.open()
    [room] = FakeRoom.instances
    env.everyone_enters(room, seats=("1", "2"))
    room.view.player_names["7"] = "Stranger"
    env.db.update_codenames_player_names(room.room_id, {"7": "Stranger"})
    env.db.claim_codenames_player(room.room_id, "7", "777")  # linked, but not one of the players
    await env.update(room, 2)
    assert room.did("host") == [("host", "1"), ("host", "2")]


async def test_without_a_lineup_players_choose_seats_and_start_themselves(env):
    await env.open()
    [room] = FakeRoom.instances
    env.everyone_enters(room)
    room.view.rosters = _rosters(blue=("1", "2"), red=("3", "4"))
    await env.update(room)
    env.now += 1000
    await env.update(room)
    assert {a[0] for a in room.actions} == {"host"}


async def test_a_tournament_match_runs_from_game_to_game(env):
    env.bind(GAME_1)
    room = await _start_game_1(env)
    assert room.view.rosters == _rosters(blue=("1", "2"), red=("3", "4"))
    first_words = room.did("start")[0][1]
    assert len(set(first_words)) == 25

    _finish(room)
    await env.update(room)
    env.db.enqueue_bridge_result("room-1:m1", channel_id=str(CHANNEL), external_ref="R1M1", payload={})
    env.now += 1000
    await env.update(room)
    assert room.did("again") == []  # the tournament hasn't handled the result yet

    env.bind({**GAME_2, "last_event_id": "room-1:m1"})
    await env.update(room)
    assert room.did("again") == []  # time to look at the final board
    env.now += NEXT_DELAY
    await env.update(room, 3)
    assert len(room.did("again")) == 1
    assert room.view.rosters == _rosters(blue=("2", "1"), red=("4", "3"))
    env.now += START_DELAY
    await env.update(room)
    assert room.view.phase == "in_progress"
    assert not set(first_words) & set(room.did("start")[1][1])  # no word comes back


async def test_nothing_starts_until_everyone_has_entered(env):
    env.bind(GAME_1)
    await env.open()
    [room] = FakeRoom.instances
    env.everyone_enters(room, seats=("1", "2", "3"))
    await env.update(room, 2)
    env.now += 1000
    await env.update(room, 2)
    assert room.did("start") == []
    assert room.view.rosters == _rosters(blue=("1", "2"), red=("3", ""))


async def test_someone_changing_seat_is_put_back_and_the_wait_starts_over(env):
    env.bind(GAME_1)
    await env.open()
    [room] = FakeRoom.instances
    env.everyone_enters(room)
    await env.update(room, 2)
    env.now += START_DELAY - 1
    room.view.rosters = _rosters(blue=("1", "2 4"), red=("3", ""))
    room.view.teams_locked = True
    await env.update(room)
    assert room.actions[-2:] == [("unlock",), ("join", "red", "operatives", "4")]
    env.now += 2
    await env.update(room)
    assert room.did("start") == []


async def test_an_ignored_start_is_retried_later(env):
    env.bind(GAME_1)
    await env.open()
    [room] = FakeRoom.instances
    env.everyone_enters(room)
    await env.update(room, 2)
    room.deaf = True
    env.now += START_DELAY
    await env.update(room, 3)
    assert len(room.did("start")) == 1
    env.now += START_DELAY
    await env.update(room)
    assert len(room.did("start")) == 2


async def test_the_bot_wakes_up_by_itself_when_the_wait_is_over(env):
    env.bind(GAME_1)
    env.tables.start_delay = 0.02
    env.tables._clock = asyncio.get_running_loop().time
    await env.open()
    [room] = FakeRoom.instances
    env.everyone_enters(room)
    await env.update(room, 2)
    async with asyncio.timeout(2):
        while not room.did("start"):
            await asyncio.sleep(0.01)


async def test_another_word_language_is_left_to_the_players(env):
    env.bind(GAME_1)
    await env.open()
    [room] = FakeRoom.instances
    room.view.word_language = "de"
    env.everyone_enters(room)
    await env.update(room, 2)
    env.now += 1000
    await env.update(room)
    assert room.did("start") == []


async def test_a_bot_that_is_not_host_leaves_the_room_alone(env):
    env.bind(GAME_1)
    await env.open()
    [room] = FakeRoom.instances
    room.view.host_ids = ["1"]
    env.everyone_enters(room)
    await env.update(room)
    assert room.actions == []


async def test_a_standalone_table_plays_its_lineup_once(env):
    room = await _start_game_1(env, lineup=GAME_1)
    _finish(room)
    await env.update(room)
    env.now += 1000
    await env.update(room, 2)
    assert room.did("again") == []
    table = env.db.get_codenames_table(room.room_id)
    env.db.add_codenames_table(dataclasses.replace(table, lineup=GAME_2))
    await env.update(room)
    env.now += NEXT_DELAY
    await env.update(room)
    assert len(room.did("again")) == 1


async def test_only_players_who_are_not_in_the_room_are_pinged(env):
    env.bind(GAME_1)
    await env.open()
    [room] = FakeRoom.instances
    env.everyone_enters(room, seats=("1", "2", "3"))
    await env.update(room)
    [ping] = env.channel.pings
    assert "I'll put you in your seat" in ping.content
    assert [u.id for u in ping.kwargs["allowed_mentions"].users] == [444]


async def test_rooms_the_bot_did_not_create_are_never_touched(env):
    env.bind(GAME_1)
    await env.monitor.watch_room("theirs", guild_id=GUILD, channel_id=str(CHANNEL), created_by_discord_user_id="111")
    [room] = FakeRoom.instances
    env.everyone_enters(room)
    await env.update(room)
    assert room.actions == []


# ----------------------------------------------------------------------
# Seating plan
# ----------------------------------------------------------------------

LINEUP = cards.Lineup.from_binding(GAME_1)


def test_plan_is_empty_when_everyone_sits_right():
    assert plan_seats(_view(rosters=_rosters(blue=("1", "2"), red=("3", "4"))), LINEUP, USER) == ([], [])


def test_plan_seats_only_one_of_a_players_devices_preferring_the_connected_one():
    view = _view(names={**NAMES, "5": "Ann phone"}, connected_ids=["5"], rosters=_rosters(blue=("", "2"), red=("3", "4")))
    assert plan_seats(view, LINEUP, {**USER, "5": "111"}) == ([("blue", "spymasters", "5")], [])


def test_plan_moves_a_second_device_out_of_the_wrong_seat():
    view = _view(names={**NAMES, "5": "Ann phone"}, rosters=_rosters(blue=("1", "2"), red=("3", "4 5")))
    assert plan_seats(view, LINEUP, {**USER, "5": "111"}) == ([("blue", "spymasters", "5")], [])


def test_plan_leaves_a_seated_stranger_until_everyone_expected_is_known():
    view = _view(names={**NAMES, "9": "Who"}, rosters=_rosters(blue=("1", "2"), red=("3", "4 9")))
    assert plan_seats(view, LINEUP, USER) == ([], ["9"])
    assert plan_seats(view, LINEUP, {k: v for k, v in USER.items() if k != "4"}) == ([], [])


def test_the_word_list_is_usable():
    assert len(WORDS) == len(set(WORDS)) >= 400
    assert all(word.isalpha() and word.isupper() for word in WORDS)


def test_tables_survive_a_restart(database):
    database.get_or_create_codenames_room("r", bot_credentials="c", bot_name="b")
    database.add_codenames_table(CodenamesTable("r", GUILD, "5", "999", ["1"], GAME_1))
    table = database.get_codenames_table("r")
    assert (table.players, table.lineup, bool(table.created_at)) == (["1"], GAME_1, True)
    assert database.get_codenames_table("other") is None
