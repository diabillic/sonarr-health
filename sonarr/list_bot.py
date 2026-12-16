"""Discord Release Bot adapter for Sonarr import-list review cards.

Connects outbound via discord.py with Intents.none(), never sets presence or slash commands, and
only responds to button clicks matching `sonarr_list:(add|remove):<6-hex-id>` so other bots sharing
the Release Bot token (`rss`, `radarr`) are completely untouched.
"""

from __future__ import annotations

import asyncio
import logging
import re
import threading
import time
from typing import Any, Callable

from .list_review import CUSTOM_ID_PREFIX, ListReviewManager
from .notice import Message

log = logging.getLogger(__name__)

_CUSTOM_ID = re.compile(rf"^{re.escape(CUSTOM_ID_PREFIX)}:(add|remove):([0-9a-f]{{6}})$")
CALL_TIMEOUT = 30


def parse_custom_id(value: str) -> tuple[str, str] | None:
    m = _CUSTOM_ID.match(value or "")
    return (m.group(1), m.group(2)) if m else None


async def handle_component_interaction(
    interaction: Any, manager: ListReviewManager | None, *, run_sync=asyncio.to_thread
) -> None:
    """Handle one component interaction; ignores any custom_id outside this agent's prefix."""
    parsed = parse_custom_id((interaction.data or {}).get("custom_id", ""))
    if parsed is None:
        return
    action, pid = parsed
    await interaction.response.defer(ephemeral=True, thinking=True)
    if manager is None:
        answer = "Starting up: try again in a moment."
    else:
        try:
            answer = await run_sync(
                manager.click, action, pid, interaction.user.id, interaction.user.display_name
            )
        except Exception as exc:
            log.error("List review post %s: %s click failed (%s)", pid, action, type(exc).__name__)
            answer = "Something went wrong: try again."
    await interaction.followup.send(answer, ephemeral=True)


def run_bot_with_backoff(
    start_once: Callable[[], None],
    *,
    is_login_failure: Callable[[Exception], bool],
    on_login_failure: Callable[[Exception], None],
    sleep: Callable[[float], None] = time.sleep,
    initial_delay: float = 5,
    max_delay: float = 300,
) -> None:
    """Keep the bot thread alive across transient network/Discord startup errors; stop on bad token."""
    delay = initial_delay
    while True:
        try:
            start_once()
            return
        except Exception as exc:
            if is_login_failure(exc):
                log.error("List review Discord login failed; check DISCORD_BOT_TOKEN")
                on_login_failure(exc)
                return
            log.warning("List review Discord bot disconnected (%s); retrying in %ss", type(exc).__name__, delay)
            sleep(delay)
            delay = min(delay * 2, max_delay)


def start_bot_thread(token: str, channel_id: int, manager: ListReviewManager) -> threading.Thread:
    """Start the discord.py Release Bot client in a daemon thread with its own asyncio loop."""
    import discord

    logging.getLogger("discord").setLevel(logging.WARNING)
    styles = {
        "success": discord.ButtonStyle.success,
        "danger": discord.ButtonStyle.danger,
        "primary": discord.ButtonStyle.primary,
        "secondary": discord.ButtonStyle.secondary,
    }

    def to_view(controls: list[tuple[str, str, str]], pid: str) -> discord.ui.View:
        view = discord.ui.View(timeout=None)
        for action, label, style in controls:
            view.add_item(
                discord.ui.Button(
                    label=label,
                    style=styles.get(style, discord.ButtonStyle.secondary),
                    custom_id=f"{CUSTOM_ID_PREFIX}:{action}:{pid}",
                )
            )
        return view

    class DiscordChat:
        def __init__(self, client: discord.Client, cid: int, loop: asyncio.AbstractEventLoop):
            self.client, self.channel_id, self.loop = client, cid, loop

        def _run(self, coro):
            return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout=CALL_TIMEOUT)

        def _channel(self):
            return self.client.get_partial_messageable(self.channel_id)

        def post(self, pid: str, embed: dict, controls: list[tuple[str, str, str]]) -> str | None:
            async def go():
                view = to_view(controls, pid)
                msg = await self._channel().send(
                    embed=discord.Embed.from_dict(embed),
                    view=view,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                view.stop()
                return str(msg.id)

            try:
                return self._run(go())
            except Exception as exc:
                log.warning("List review Discord post failed (%s)", type(exc).__name__)
                return None

        def edit(self, pid: str, message_id: str, embed: dict, controls: list[tuple[str, str, str]]) -> bool:
            async def go():
                view = to_view(controls, pid)
                await self._channel().get_partial_message(int(message_id)).edit(
                    embed=discord.Embed.from_dict(embed),
                    view=view,
                )
                view.stop()

            try:
                self._run(go())
                return True
            except Exception as exc:
                log.warning("List review Discord edit failed (%s)", type(exc).__name__)
                return False

    class ListReviewBot(discord.Client):
        def __init__(self):
            super().__init__(intents=discord.Intents.none())

        async def on_ready(self):
            loop = asyncio.get_running_loop()
            manager.set_chat(DiscordChat(self, channel_id, loop))
            log.info("List review bot connected to Discord as %s", self.user)
            try:
                await asyncio.to_thread(manager.deliver)
            except Exception as exc:
                log.warning("List review initial delivery failed (%s)", type(exc).__name__)

        async def on_interaction(self, interaction: discord.Interaction):
            if interaction.type != discord.InteractionType.component:
                return
            await handle_component_interaction(interaction, manager)

    def _start_once() -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        bot = ListReviewBot()

        async def _serve() -> None:
            async with bot:
                await bot.start(token)

        try:
            loop.run_until_complete(_serve())
        finally:
            loop.close()

    def _run_bot() -> None:
        run_bot_with_backoff(
            _start_once,
            is_login_failure=lambda exc: isinstance(exc, discord.LoginFailure),
            on_login_failure=lambda exc: manager.report(Message(
                title="Sonarr list-review Discord bot failed to log in (invalid DISCORD_BOT_TOKEN?)",
                level="error",
                author="Sonarr list review",
            )),
        )

    thread = threading.Thread(target=_run_bot, name="list-review-bot", daemon=True)
    thread.start()
    return thread
