"""BGA now sends anonymous visitors of a running game to its sign-in page.

That redirect used to be read as "the table is gone", which closed running
games and posted a winner straight after they started.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from bga_turn.bga.client import BgaClient, BgaLoginRequiredError, BgaTableUnavailableError
from bga_turn.bga.models import BgaTableInfo
from bga_turn.bga.monitor import BgaMonitor

LOGIN_URL = "https://en.boardgamearena.com/account?warn&redirect=%2F5%2Fwingspan%3Ftable%3D966610000"


def test_login_wall_url_is_recognised():
    assert BgaClient._is_login_wall_url(LOGIN_URL)
    assert BgaClient._is_login_wall_url("https://boardgamearena.com/account")
    assert not BgaClient._is_login_wall_url("https://en.boardgamearena.com/5/wingspan?table=966610000")
    assert not BgaClient._is_login_wall_url("https://en.boardgamearena.com/lobby")


def _table_info() -> BgaTableInfo:
    return BgaClient().build_public_table_info(
        table_id="966610000",
        table_url="https://boardgamearena.com/5/wingspan?table=966610000",
        base_url="https://boardgamearena.com",
        gameserver="5",
        game_name="wingspan",
    )


def test_redirect_to_sign_in_page_is_not_table_unavailable(monkeypatch):
    client = BgaClient()
    response = SimpleNamespace(status_code=200, url=LOGIN_URL, text="<html></html>", headers={})
    monkeypatch.setattr(client, "_http_get", lambda *a, **k: response)
    with pytest.raises(BgaLoginRequiredError) as caught:
        client._load_public_bootstrap(_table_info())
    assert not isinstance(caught.value, BgaTableUnavailableError)


def test_redirect_to_lobby_is_still_table_unavailable(monkeypatch):
    client = BgaClient()
    response = SimpleNamespace(
        status_code=200, url="https://en.boardgamearena.com/lobby", text="<html></html>", headers={}
    )
    monkeypatch.setattr(client, "_http_get", lambda *a, **k: response)
    with pytest.raises(BgaTableUnavailableError):
        client._load_public_bootstrap(_table_info())


class _FakeClient:
    def __init__(self, *, status: str, finished: bool):
        self.snapshot = SimpleNamespace(status=status, is_finished=finished)

    def fetch_public_table_snapshot(self, table_id, base_url):
        return self.snapshot


@pytest.mark.parametrize(
    ("status", "finished", "expected"),
    [("play", False, True), ("asyncplay", False, True), ("archive", True, False), ("open", False, False)],
)
async def test_table_still_running_checks_public_status(database, bot, status, finished, expected):
    monitor = BgaMonitor(bot, database, bga_client=_FakeClient(status=status, finished=finished), poll_seconds=15)

    async def subscriptions(table_id):
        return [SimpleNamespace(base_url="https://boardgamearena.com")]

    monitor._subscriptions_for_table = subscriptions
    assert await monitor._table_still_running("966610000") is expected


class _Response:
    def __init__(self, *, url, text="", status_code=200, payload=None):
        self.url = url
        self.text = text
        self.status_code = status_code
        self.headers = {}
        self._payload = payload

    def json(self):
        return self._payload


def _signing_client(monkeypatch, *, success: bool):
    client = BgaClient(username="botaccount", password="secret")
    posts = []

    class _Session:
        def post(self, url, data=None, headers=None, timeout=None):
            posts.append((url, data, headers))
            return _Response(
                url=url,
                payload={"status": 1, "data": {"success": success, "username": "BotAccount", "message": "Wrong password"}},
            )

    monkeypatch.setattr(client, "_get_session", lambda: _Session())
    monkeypatch.setattr(
        client,
        "_http_get",
        lambda url, **k: _Response(url="https://en.boardgamearena.com/account", text="requestToken: 'abc123'"),
    )
    return client, posts


def test_sign_in_posts_credentials_with_the_page_token(monkeypatch):
    client, posts = _signing_client(monkeypatch, success=True)
    assert client.sign_in() is True
    assert client.signed_in_as == "BotAccount"
    url, data, headers = posts[0]
    assert url == "https://en.boardgamearena.com/account/auth/loginUserWithPassword.html"
    assert data["username"] == "botaccount" and data["password"] == "secret"
    assert data["request_token"] == "abc123" and headers["X-Request-Token"] == "abc123"


def test_failed_sign_in_is_not_retried_straight_away(monkeypatch):
    client, posts = _signing_client(monkeypatch, success=False)
    assert client.sign_in() is False
    assert client.sign_in() is False
    assert len(posts) == 1


def test_no_credentials_means_no_sign_in():
    assert BgaClient().has_credentials is False
    assert BgaClient().sign_in() is False


def test_login_wall_signs_in_and_retries_the_game_page(monkeypatch):
    client = BgaClient(username="botaccount", password="secret")
    game_url = "https://en.boardgamearena.com/5/wingspan?table=966610000"
    pages = [_Response(url=LOGIN_URL), _Response(url=game_url, text="<html></html>")]
    monkeypatch.setattr(client, "_http_get", lambda *a, **k: pages.pop(0))
    monkeypatch.setattr(client, "sign_in", lambda: True)
    # The retried page is the game itself, so the sign-in wall is no longer the error.
    with pytest.raises(Exception) as caught:
        client._load_public_bootstrap(_table_info())
    assert not isinstance(caught.value, BgaLoginRequiredError)
    assert pages == []


def _forbidden():
    import discord

    return discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), {"code": 50013, "message": "Missing Permissions"})


async def test_missing_permission_to_post_does_not_raise(database, bot, monkeypatch):
    """A 403 on sending must not escape, or a finished table is never cleaned up."""
    monitor = BgaMonitor(bot, database, bga_client=None, poll_seconds=15)
    channel = SimpleNamespace(id=1001)

    async def resolve_channel(subscription, table_id):
        return channel

    async def no_message(subscription, channel):
        return None

    async def no_users(card):
        return []

    async def forbidden_call(*args, **kwargs):
        raise _forbidden()

    monkeypatch.setattr(monitor, "_resolve_channel", resolve_channel)
    monkeypatch.setattr(monitor, "_is_supported_message_channel", lambda channel: True)
    monkeypatch.setattr(monitor, "_card_data", lambda **kwargs: SimpleNamespace())
    monkeypatch.setattr("bga_turn.bga.monitor.cards.card_signature", lambda card: "sig")
    monkeypatch.setattr("bga_turn.bga.monitor.cards.build_card", lambda card, users: object())
    monkeypatch.setattr(monitor, "_resolve_tracked_message", no_message)
    monkeypatch.setattr(monitor, "_linked_users_for_card", no_users)
    monkeypatch.setattr(monitor.discord, "io_allowed", lambda: True)
    monkeypatch.setattr(monitor.discord, "call", forbidden_call)

    subscription = SimpleNamespace(subscription_id=1, channel_id="1001")
    await monitor._publish_or_update_lifecycle_message_locked(
        subscription=subscription,
        table_id="952044409",
        lifecycle_state=BgaMonitor.LIFECYCLE_FINISHED,
        waiting_ids=[],
        player_names={},
        snapshot=None,
    )
