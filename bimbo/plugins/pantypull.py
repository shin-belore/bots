import asyncio
import os
import random
import time

import discord
from discord import app_commands
from discord.ext import commands
from redgifs.aio import API
from redgifs.enums import Order
from redgifs.errors import InvalidTag

from plugins.media_grabber import MAX_SIZE_BYTES, compress_image, compress_video

RAW_PANTYPULL_TAGS = os.environ["PANTYPULL_TAGS"]
PANTYPULL_TAGS: list[str] = list(
    dict.fromkeys(part.strip().lower() for part in RAW_PANTYPULL_TAGS.split(",") if part.strip())
)

MIN_VIDEO_BYTES = 10_000
MIN_IMAGE_BYTES = 1_024

RATE_LIMIT_MAX_USES = int(os.getenv("PANTYPULL_RATE_LIMIT_MAX_USES", "3"))
RATE_LIMIT_WINDOW_SECONDS = float(os.getenv("PANTYPULL_RATE_LIMIT_WINDOW_SECONDS", "60.0"))


def _parse_int_env(name: str) -> int | None:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _parse_int_set_env(name: str) -> set[int]:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return set()
    ids: set[int] = set()
    for part in raw.split(","):
        token = part.strip()
        if not token:
            continue
        try:
            ids.add(int(token))
        except ValueError:
            continue
    return ids


OWNER_USER_ID = _parse_int_env("OWNER_USER_ID")
ALLOWED_ROLE_IDS = _parse_int_set_env("ALLOWED_ROLE_IDS")


class PantypullPlugin(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.rg_api: API | None = None
        self.user_hits: dict[int, list[float]] = {}

    async def cog_load(self):
        self.rg_api = API()
        await self.rg_api.login()

    async def cog_unload(self):
        if self.rg_api:
            await self.rg_api.close()

    async def _ensure_logged_in(self, force_refresh: bool = False) -> API:
        if force_refresh and self.rg_api is not None:
            try:
                await self.rg_api.close()
            except Exception:
                pass
            self.rg_api = None

        if self.rg_api is None:
            self.rg_api = API()
            await self.rg_api.login()
        return self.rg_api

    @staticmethod
    def _is_token_expired(exc: Exception) -> bool:
        text = str(exc)
        return "TokenExpired" in text or getattr(exc, "status", None) == 401

    def _is_exempt(self, interaction: discord.Interaction) -> bool:
        if OWNER_USER_ID is not None and interaction.user.id == OWNER_USER_ID:
            return True
        if ALLOWED_ROLE_IDS and isinstance(interaction.user, discord.Member):
            user_role_ids = {role.id for role in interaction.user.roles}
            if user_role_ids & ALLOWED_ROLE_IDS:
                return True
        return False

    def _check_rate_limit(self, user_id: int) -> float | None:
        now = time.monotonic()
        cutoff = now - RATE_LIMIT_WINDOW_SECONDS
        recent = [ts for ts in self.user_hits.get(user_id, []) if ts > cutoff]
        if len(recent) >= RATE_LIMIT_MAX_USES:
            retry_after = max(0.1, recent[0] + RATE_LIMIT_WINDOW_SECONDS - now)
            self.user_hits[user_id] = recent
            return retry_after
        recent.append(now)
        self.user_hits[user_id] = recent
        return None

    @app_commands.command(name="pantypull", description="Fetch a random RedGIFs clip or image")
    @app_commands.describe(
        media_type="Optional: video or image",
        tag="Optional: RedGIFs tag to search",
    )
    @app_commands.choices(
        media_type=[
            app_commands.Choice(name="video", value="video"),
            app_commands.Choice(name="image", value="image"),
        ]
    )
    async def pantypull(
        self,
        interaction: discord.Interaction,
        media_type: app_commands.Choice[str] | None = None,
        tag: str | None = None,
    ):
        if not self._is_exempt(interaction):
            retry_after = self._check_rate_limit(interaction.user.id)
            if retry_after is not None:
                await interaction.response.send_message(
                    f"Slow down a bit—try `/pantypull` again in **{retry_after:.1f}s**.",
                    ephemeral=True,
                )
                return

        await interaction.response.defer(thinking=True)
        rg_api = await self._ensure_logged_in()

        chosen_type = media_type.value if media_type else random.choice(["video", "image"])
        clean_tag = (tag or "").strip().lower()
        chosen_tag = clean_tag or random.choice(PANTYPULL_TAGS)
        raw_file: str | None = None
        final_file: str | None = None

        try:
            if chosen_type == "video":
                try:
                    result = await rg_api.search(chosen_tag, order=Order.TRENDING, count=20)
                except Exception as e:
                    if not self._is_token_expired(e):
                        raise
                    rg_api = await self._ensure_logged_in(force_refresh=True)
                    result = await rg_api.search(chosen_tag, order=Order.TRENDING, count=20)

                items = list(result.gifs) if result and result.gifs else []
                random.shuffle(items)

                for item in items[:5]:
                    hd_url = getattr(getattr(item, "urls", None), "hd", None)
                    if not hd_url:
                        continue
                    raw_file = f"/tmp/pp_{item.id}.mp4"
                    await rg_api.download(hd_url, raw_file)
                    if not os.path.exists(raw_file) or os.path.getsize(raw_file) < MIN_VIDEO_BYTES:
                        continue
                    if os.path.getsize(raw_file) > MAX_SIZE_BYTES:
                        final_file = f"/tmp/pp_{item.id}_comp.mp4"
                        await compress_video(raw_file, final_file)
                    else:
                        final_file = raw_file
                    await interaction.followup.send(
                        content=f"Tag: `{chosen_tag}`",
                        file=discord.File(final_file),
                    )
                    return
            else:
                try:
                    result = await rg_api.search_image(chosen_tag, order=Order.TRENDING, count=20)
                except Exception as e:
                    if not self._is_token_expired(e):
                        raise
                    rg_api = await self._ensure_logged_in(force_refresh=True)
                    result = await rg_api.search_image(chosen_tag, order=Order.TRENDING, count=20)

                items = list(result.images) if result and result.images else []
                random.shuffle(items)

                for item in items[:5]:
                    hd_url = getattr(getattr(item, "urls", None), "hd", None)
                    if not hd_url:
                        continue
                    raw_file = f"/tmp/pp_{item.id}.jpg"
                    await rg_api.download(hd_url, raw_file)
                    if not os.path.exists(raw_file) or os.path.getsize(raw_file) < MIN_IMAGE_BYTES:
                        continue
                    if os.path.getsize(raw_file) > MAX_SIZE_BYTES:
                        final_file = f"/tmp/pp_{item.id}_comp.jpg"
                        await asyncio.to_thread(compress_image, raw_file, final_file)
                    else:
                        final_file = raw_file
                    await interaction.followup.send(
                        content=f"Tag: `{chosen_tag}`",
                        file=discord.File(final_file),
                    )
                    return

            await interaction.followup.send("That tag is not available.", ephemeral=True)
        except InvalidTag:
            await interaction.followup.send("That tag is not available.", ephemeral=True)
        except Exception as e:
            if hasattr(self.bot, "log_error"):
                await self.bot.log_error("pantypull", e)
            await interaction.followup.send("Hit a snag pulling that—try again in a sec.")
        finally:
            for path in {raw_file, final_file}:
                if path and os.path.exists(path):
                    try:
                        os.remove(path)
                    except OSError:
                        pass

    @pantypull.autocomplete("tag")
    async def pantypull_tag_autocomplete(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        needle = current.strip().lower()
        suggestions = list(dict.fromkeys(PANTYPULL_TAGS))
        if needle:
            matches = [t for t in suggestions if needle in t.lower()]
            if needle not in [t.lower() for t in matches]:
                matches.insert(0, current.strip())
        else:
            matches = suggestions
        return [app_commands.Choice(name=t, value=t) for t in matches[:25]]


async def setup(bot: commands.Bot):
    await bot.add_cog(PantypullPlugin(bot))