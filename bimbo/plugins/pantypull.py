import asyncio
import os
import random

import discord
from discord import app_commands
from discord.ext import commands
from redgifs.aio import API
from redgifs.enums import Order

from plugins.media_grabber import MAX_SIZE_BYTES, compress_image, compress_video

PANTYPULL_TAGS = ["panty peel", "upskirt"]
MIN_VIDEO_BYTES = 10_000
MIN_IMAGE_BYTES = 1_024


class PantypullPlugin(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.rg_api: API | None = None

    async def cog_load(self):
        self.rg_api = API()
        await self.rg_api.login()

    async def cog_unload(self):
        if self.rg_api:
            await self.rg_api.close()

    @app_commands.command(name="pantypull", description="Fetch a random RedGIFs clip or image")
    @app_commands.describe(
        media_type="Optional: video or image",
        tag="Optional: RedGIFs tag to search (defaults to a random preset tag)",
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
        await interaction.response.defer(thinking=True)
        assert self.rg_api is not None

        chosen_type = media_type.value if media_type else random.choice(["video", "image"])
        clean_tag = (tag or "").strip().lower()
        chosen_tag = clean_tag or random.choice(PANTYPULL_TAGS)
        raw_file: str | None = None
        final_file: str | None = None

        try:
            if chosen_type == "video":
                result = await self.rg_api.search(chosen_tag, order=Order.TRENDING, count=20)
                items = list(result.gifs) if result and result.gifs else []
                random.shuffle(items)

                for item in items[:5]:
                    hd_url = getattr(getattr(item, "urls", None), "hd", None)
                    if not hd_url:
                        continue
                    raw_file = f"/tmp/pp_{item.id}.mp4"
                    await self.rg_api.download(hd_url, raw_file)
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
                result = await self.rg_api.search_image(chosen_tag, order=Order.TRENDING, count=20)
                items = list(result.images) if result and result.images else []
                random.shuffle(items)

                for item in items[:5]:
                    hd_url = getattr(getattr(item, "urls", None), "hd", None)
                    if not hd_url:
                        continue
                    raw_file = f"/tmp/pp_{item.id}.jpg"
                    await self.rg_api.download(hd_url, raw_file)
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

            await interaction.followup.send(
                f"Couldn't pull a clean clip for `{chosen_tag}` right now—try `/pantypull` again."
            )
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
        suggestions = list(dict.fromkeys(PANTYPULL_TAGS + ["ahegao", "girlcock"]))
        if needle:
            matches = [t for t in suggestions if needle in t.lower()]
            if needle not in [t.lower() for t in matches]:
                matches.insert(0, current.strip())
        else:
            matches = suggestions
        return [app_commands.Choice(name=t, value=t) for t in matches[:25]]


async def setup(bot: commands.Bot):
    await bot.add_cog(PantypullPlugin(bot))