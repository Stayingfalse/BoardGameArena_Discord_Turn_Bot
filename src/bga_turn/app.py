from __future__ import annotations

import asyncio
import logging
import os
from importlib.resources import files
from pathlib import Path
from urllib.parse import urlparse

import discord
from discord.ext import commands
from dotenv import load_dotenv

WORKDIR = Path.cwd()
load_dotenv(dotenv_path=WORKDIR / ".env", encoding="utf-8-sig")

from .bga.client import BgaClient
from .bga.commands import BgaCommands
from .database import Database
from .i18n import tr
from .bga.monitor import BgaMonitor
from .bga.views import LinkSelfPersistentView
from .bridge.api import create_bridge_app, register_bridge_routes, start_bridge_server
from .bridge.service import TournamentBridge
from .codenames.commands import CodenamesCommands
from .codenames.identity import DEFAULT_BOT_NAMES, parse_bot_names
from .codenames.monitor import CodenamesMonitor
from .codenames.tables import CodenamesTables
from .codenames.views import ClaimSeatPersistentView


def setup_logging() -> None:
    log_level_name = os.getenv("LOG_LEVEL", "INFO").upper()
    log_level = getattr(logging, log_level_name, logging.INFO)
    logging.basicConfig(
        level=log_level,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )


def env_flag(name: str, *, default: bool = False) -> bool:
    raw_value = os.getenv(name)
    if raw_value is None or not raw_value.strip():
        return default
    return raw_value.strip().lower() in {"1", "true", "yes", "on"}


def _validate_dashboard_config(
    *,
    dashboard_base_url: str,
    client_id: str,
    client_secret: str,
    dashboard_secret_key: str,
) -> str:
    missing = [
        name
        for name, value in (
            ("DISCORD_CLIENT_ID", client_id),
            ("DISCORD_CLIENT_SECRET", client_secret),
            ("DASHBOARD_SECRET_KEY", dashboard_secret_key),
            ("DASHBOARD_BASE_URL", dashboard_base_url),
        )
        if not value.strip()
    ]
    if missing:
        raise RuntimeError(
            "Dashboard enabled but missing required environment variables: "
            + ", ".join(missing)
        )

    parsed = urlparse(dashboard_base_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise RuntimeError("DASHBOARD_BASE_URL must be an absolute http(s) URL with host.")
    if parsed.path not in {"", "/"} or parsed.params or parsed.query or parsed.fragment:
        raise RuntimeError("DASHBOARD_BASE_URL must not include path, params, query, or fragment.")

    host = (parsed.hostname or "").lower()
    is_local_http = parsed.scheme == "http" and host in {"localhost", "127.0.0.1", "::1"}
    if parsed.scheme != "https" and not is_local_http:
        raise RuntimeError(
            "DASHBOARD_BASE_URL must use HTTPS for non-local deployments so auth cookies are secure."
        )

    return f"{parsed.scheme}://{parsed.netloc}".rstrip("/")


class BgaDiscordBot(commands.Bot):
    def __init__(
        self,
        *,
        database: Database,
        bga_client: BgaClient,
        poll_seconds: int,
        dev_guild_ids: list[int],
        clear_global_commands: bool,
        default_recruiting_only: bool = False,
        default_delete_invite_message: bool = False,
        new_guild_delete_invite_message: bool = True,
        default_forced_channel_id: str | None = None,
        codenames_enabled: bool = True,
        codenames_bot_names: tuple[str, ...] = DEFAULT_BOT_NAMES,
        codenames_idle_hours: float = 168.0,
        codenames_reminder_hours: float = 24.0,
        codenames_ping_threads: bool = True,
        bridge_token: str = "",
        bridge_callback_urls: tuple[str, ...] = (),
    ) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(command_prefix="!", intents=intents)
        self.database = database
        self.bga_client = bga_client
        self.dev_guild_ids = dev_guild_ids
        self.clear_global_commands = clear_global_commands
        self.monitor = BgaMonitor(
            self,
            database,
            bga_client,
            poll_seconds,
            default_recruiting_only=default_recruiting_only,
            default_forced_channel_id=default_forced_channel_id,
        )
        self.codenames_monitor = (
            CodenamesMonitor(
                self,
                database,
                bot_names=codenames_bot_names,
                idle_hours=codenames_idle_hours,
                reminder_hours=codenames_reminder_hours,
                ping_threads=codenames_ping_threads,
            )
            if codenames_enabled
            else None
        )
        self.codenames_tables = (
            CodenamesTables(database, self.codenames_monitor) if self.codenames_monitor is not None else None
        )
        self.bridge = (
            TournamentBridge(
                database,
                self.codenames_monitor,
                token=bridge_token,
                callback_urls=list(bridge_callback_urls),
                tables=self.codenames_tables,
            )
            if self.codenames_monitor is not None and bridge_token
            else None
        )
        self._default_recruiting_only = default_recruiting_only
        self._default_forced_channel_id = default_forced_channel_id
        self._default_delete_invite_message = default_delete_invite_message
        self._new_guild_delete_invite_message = new_guild_delete_invite_message
        self.logger = logging.getLogger(__name__)
        self._startup_completed = False

    async def setup_hook(self) -> None:
        await self.add_cog(
            BgaCommands(
                self.database,
                self.bga_client,
                self.monitor,
                default_delete_invite_message=self._default_delete_invite_message,
            )
        )
        # Register a persistent view so the self-link button on existing messages
        # continues to work after a bot restart.
        self.add_view(LinkSelfPersistentView())
        if self.codenames_monitor is not None:
            await self.add_cog(
                CodenamesCommands(
                    self.database,
                    self.codenames_monitor,
                    default_forced_channel_id=self._default_forced_channel_id,
                    bridge=self.bridge,
                )
            )
            self.add_view(ClaimSeatPersistentView())

    async def _clear_global_commands(self) -> int:
        deleted_count = 0
        for command in await self.tree.fetch_commands():
            await command.delete()
            deleted_count += 1
        return deleted_count

    async def on_ready(self) -> None:
        if self._startup_completed:
            return

        if self.clear_global_commands:
            if not self.dev_guild_ids:
                self.logger.info(tr("global_cleanup_skipped_no_guild"))
            else:
                deleted_count = await self._clear_global_commands()
                self.logger.info(tr("global_cleanup_done", count=deleted_count))

        if self.dev_guild_ids:
            for guild_id in self.dev_guild_ids:
                guild = discord.Object(id=guild_id)
                self.tree.copy_global_to(guild=guild)
                synced = await self.tree.sync(guild=guild)
                self.logger.info(tr("guild_sync", guild_id=guild_id, count=len(synced)))
        else:
            synced = await self.tree.sync()
            self.logger.info(tr("global_sync", count=len(synced)))

        self._log_invite_url()
        self.monitor.start()
        if self.codenames_monitor is not None:
            await self.codenames_monitor.start()
        if self.bridge is not None:
            self.bridge.start()
        self._startup_completed = True

    async def on_guild_join(self, guild: discord.Guild) -> None:
        guild_id = str(guild.id)
        await asyncio.to_thread(
            self.database.upsert_guild_settings,
            guild_id,
            recruiting_only=self._default_recruiting_only,
            delete_invite_message=self._new_guild_delete_invite_message,
            forced_channel_id=self._default_forced_channel_id,
        )
        self.logger.info("Initialized guild settings for joined guild %s.", guild_id)

    async def on_guild_remove(self, guild: discord.Guild) -> None:
        guild_id = str(guild.id)
        removed_watches = await asyncio.to_thread(
            self.database.remove_all_watch_subscriptions_for_guild,
            guild_id,
            outcome="cancelled",
        )
        if self.codenames_monitor is not None:
            removed_watches += await self.codenames_monitor.remove_guild(guild_id)
        await asyncio.to_thread(self.database.remove_guild_settings, guild_id)
        await asyncio.to_thread(self.database.remove_guild_scoped_users_for_guild, guild_id)
        self.logger.info("Cleaned up guild data for removed guild %s (watches=%d).", guild_id, removed_watches)

    async def close(self) -> None:
        self.monitor.stop()
        if self.bridge is not None:
            await self.bridge.stop()
        if self.codenames_tables is not None:
            await self.codenames_tables.stop()
        if self.codenames_monitor is not None:
            await self.codenames_monitor.stop()
        self.database.close()
        await super().close()

    def _log_invite_url(self) -> None:
        application_id = self.application_id or getattr(self.user, "id", None)
        if application_id is None:
            return
        permissions = discord.Permissions(
            view_channel=True,
            send_messages=True,
            send_messages_in_threads=True,
            create_private_threads=True,
            create_public_threads=True,
            embed_links=True,
            read_message_history=True,
            manage_messages=True,
            add_reactions=True,
            manage_webhooks=True,
        )
        invite_url = (
            "https://discord.com/oauth2/authorize"
            f"?client_id={application_id}"
            "&scope=bot%20applications.commands"
            f"&permissions={permissions.value}"
        )
        self.logger.info(tr("bot_invite_url", invite_url=invite_url))


async def _run_bot(
    bot: BgaDiscordBot,
    token: str,
    *,
    dashboard_enabled: bool,
    dashboard_host: str,
    dashboard_port: int,
    dashboard_base_url: str,
    client_id: str,
    client_secret: str,
    dashboard_secret_key: str,
    global_admin_ids: frozenset[str],
    bridge_host: str = "0.0.0.0",
    bridge_port: int = 8081,
) -> None:
    logger = logging.getLogger(__name__)
    if dashboard_enabled:
        try:
            from .dashboard import create_dashboard_app, start_dashboard
        except ImportError as exc:
            logger.warning("Dashboard disabled: failed to import aiohttp (%s).", exc)
            dashboard_enabled = False

    dashboard_runner = None
    if dashboard_enabled:
        app = create_dashboard_app(  # type: ignore[possibly-undefined]
            bot=bot,
            database=bot.database,
            base_url=dashboard_base_url,
            client_id=client_id,
            client_secret=client_secret,
            secret_key=dashboard_secret_key,
            global_admin_ids=global_admin_ids,
        )
        if bot.bridge is not None:
            # The dashboard's public HTTPS address doubles as the bridge's fallback.
            register_bridge_routes(app, bot.bridge, token=bot.bridge.token)
        # Bind before starting the bot so a port clash fails startup loudly.
        dashboard_runner = await start_dashboard(  # type: ignore[possibly-undefined]
            app,
            host=dashboard_host,
            port=dashboard_port,
        )

    bridge_runner = None
    if bot.bridge is not None:
        bridge_runner = await start_bridge_server(
            create_bridge_app(bot.bridge, token=bot.bridge.token), host=bridge_host, port=bridge_port
        )

    try:
        async with bot:
            await bot.start(token)
    finally:
        if bridge_runner is not None:
            await bridge_runner.cleanup()
        if dashboard_runner is not None:
            await dashboard_runner.cleanup()


def main() -> None:
    setup_logging()

    token = os.getenv("DISCORD_TOKEN")
    if not token:
        raise RuntimeError(tr("missing_discord_token"))

    db_path = Path(os.getenv("BGA_DB_PATH", "bga_bot.db")).expanduser()
    if not db_path.is_absolute():
        db_path = WORKDIR / db_path
    schema_sql = files("bga_turn").joinpath("schema.sql").read_text(encoding="utf-8")
    poll_seconds = int(os.getenv("BGA_POLL_SECONDS", "15"))
    dev_guild_id_raw = os.getenv("DISCORD_GUILD_ID")
    dev_guild_ids = (
        [int(x.strip()) for x in dev_guild_id_raw.split(",") if x.strip()]
        if dev_guild_id_raw
        else []
    )
    clear_global_commands = env_flag("DISCORD_CLEAR_GLOBAL_COMMANDS")
    enable_tableinfos_fallback = env_flag("BGA_ENABLE_TABLEINFOS_FALLBACK")
    default_recruiting_only = env_flag("BGA_RECRUITING_ONLY")
    default_delete_invite_message = env_flag("BGA_DELETE_INVITE_MESSAGE")
    # Newly joined servers tidy shared links by default (the bot's status note
    # replaces them), unless BGA_DELETE_INVITE_MESSAGE is set explicitly.
    new_guild_delete_invite_message = env_flag("BGA_DELETE_INVITE_MESSAGE", default=True)
    default_forced_channel_id = os.getenv("BGA_FORCED_CHANNEL_ID") or None
    codenames_enabled = env_flag("CODENAMES_ENABLED", default=True)
    codenames_bot_names = parse_bot_names(os.getenv("CODENAMES_BOT_NAMES"))
    codenames_idle_hours = float(os.getenv("CODENAMES_IDLE_HOURS", "168"))
    codenames_reminder_hours = float(os.getenv("CODENAMES_REMINDER_HOURS", "24"))
    codenames_ping_threads = env_flag("CODENAMES_PING_THREADS", default=True)
    bridge_token = os.getenv("BRIDGE_TOKEN", "").strip()
    bridge_host = os.getenv("BRIDGE_HOST", "0.0.0.0")
    bridge_port = int(os.getenv("BRIDGE_PORT", "8081"))
    bridge_callback_urls = tuple(
        url.strip() for url in os.getenv("BRIDGE_CALLBACK_URLS", "").split(",") if url.strip()
    )
    if bridge_token and not bridge_callback_urls:
        logging.getLogger(__name__).warning(
            "BRIDGE_TOKEN is set but BRIDGE_CALLBACK_URLS is empty: results will queue until it is set."
        )
    if bridge_token and not codenames_enabled:
        logging.getLogger(__name__).warning("BRIDGE_TOKEN is set but Codenames is disabled; the bridge is off.")
    websocket_url = os.getenv("BGA_WS_URL", "wss://ws-x1.boardgamearena.com/connection/websocket")

    dashboard_enabled = env_flag("DASHBOARD_ENABLED")
    dashboard_host = os.getenv("DASHBOARD_HOST", "0.0.0.0")
    dashboard_port = int(os.getenv("DASHBOARD_PORT", "8080"))
    dashboard_base_url = os.getenv("DASHBOARD_BASE_URL", "http://localhost:8080").rstrip("/")
    client_id = os.getenv("DISCORD_CLIENT_ID", "")
    client_secret = os.getenv("DISCORD_CLIENT_SECRET", "")
    dashboard_secret_key = os.getenv("DASHBOARD_SECRET_KEY", "")
    global_admin_ids_raw = os.getenv("GLOBAL_ADMIN_DISCORD_IDS", "")
    if not global_admin_ids_raw.strip():
        # Backward-compatible alias kept for older deployments.
        legacy_admin_ids_raw = os.getenv("GLOBAL_ADMIN_IDS", "")
        if legacy_admin_ids_raw.strip():
            logging.getLogger(__name__).warning(
                "GLOBAL_ADMIN_IDS is deprecated; use GLOBAL_ADMIN_DISCORD_IDS instead."
            )
            global_admin_ids_raw = legacy_admin_ids_raw
    global_admin_ids: frozenset[str] = frozenset(
        x.strip() for x in global_admin_ids_raw.split(",") if x.strip().isdigit()
    )
    if dashboard_enabled:
        dashboard_base_url = _validate_dashboard_config(
            dashboard_base_url=dashboard_base_url,
            client_id=client_id,
            client_secret=client_secret,
            dashboard_secret_key=dashboard_secret_key,
        )

    database = Database(db_path=db_path, schema_sql=schema_sql)
    database.initialize()
    bga_client = BgaClient(
        timeout=30,
        websocket_url=websocket_url,
        enable_tableinfos_fallback=enable_tableinfos_fallback,
        username=os.getenv("BGA_USERNAME"),
        password=os.getenv("BGA_PASSWORD"),
    )
    if bga_client.has_credentials:
        bga_client.sign_in()
    else:
        logging.getLogger(__name__).warning(
            "BGA_USERNAME / BGA_PASSWORD are not set: BGA asks visitors to sign in, "
            "so the bot cannot follow turns, only post results."
        )

    bot = BgaDiscordBot(
        database=database,
        bga_client=bga_client,
        poll_seconds=poll_seconds,
        dev_guild_ids=dev_guild_ids,
        clear_global_commands=clear_global_commands,
        default_recruiting_only=default_recruiting_only,
        default_delete_invite_message=default_delete_invite_message,
        new_guild_delete_invite_message=new_guild_delete_invite_message,
        default_forced_channel_id=default_forced_channel_id,
        codenames_enabled=codenames_enabled,
        codenames_bot_names=codenames_bot_names,
        codenames_idle_hours=codenames_idle_hours,
        codenames_reminder_hours=codenames_reminder_hours,
        codenames_ping_threads=codenames_ping_threads,
        bridge_token=bridge_token,
        bridge_callback_urls=bridge_callback_urls,
    )
    asyncio.run(
        _run_bot(
            bot,
            token,
            dashboard_enabled=dashboard_enabled,
            dashboard_host=dashboard_host,
            dashboard_port=dashboard_port,
            dashboard_base_url=dashboard_base_url,
            client_id=client_id,
            client_secret=client_secret,
            dashboard_secret_key=dashboard_secret_key,
            global_admin_ids=global_admin_ids,
            bridge_host=bridge_host,
            bridge_port=bridge_port,
        )
    )


if __name__ == "__main__":
    main()
