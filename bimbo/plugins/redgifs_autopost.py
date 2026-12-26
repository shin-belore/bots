import asyncio
import json
import os
import random
from collections import deque
from pathlib import Path

import discord
from discord.ext import commands, tasks
from redgifs.aio import API
from redgifs.enums import Order

from plugins.media_grabber import MAX_SIZE_BYTES, compress_image, compress_video

TAGS = ["panty peel", "girlcock", "upskirt", "ahegao"]
SENT_IDS_PATH = Path(__file__).resolve().parent.parent / "sent_ids.json"
MAX_SENT_IDS = 2000
MINUTES_TO_POST = os.getenv("MINUTES_TO_POST")

class RedgifsAutopostPlugin(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.rg_api: API | None = None
        self.target_channel_id = int(os.getenv("TARGET_CHANNEL_ID", "1575384732747960320"))
        self.sent_ids: deque[str] = deque(self._load_sent_ids(), maxlen=MAX_SENT_IDS)

    @staticmethod
    def _load_sent_ids() -> list[str]:
        if not SENT_IDS_PATH.exists():
            return []
        try:
            data = json.loads(SENT_IDS_PATH.read_text(encoding="utf-8"))
            return [str(x) for x in data][-MAX_SENT_IDS:] if isinstance(data, list) else []
        except Exception:
            return []

    def _save_sent_ids(self):
        try:
            SENT_IDS_PATH.write_text(json.dumps(list(self.sent_ids)), encoding="utf-8")
        except Exception as e:
            print(f"[sent_ids save error] {e}", flush=True)

    async def cog_load(self):
        self.rg_api = API()
        await self.rg_api.login()
        self.post_random_media.start()

    async def cog_unload(self):
        self.post_random_media.cancel()
        if self.rg_api:
            await self.rg_api.close()

    @tasks.loop(minutes=MINUTES_TO_POST)
    async def post_random_media(self):
        assert self.rg_api is not None
        channel = self.bot.get_channel(self.target_channel_id)
        if channel is None:
            channel = await self.bot.fetch_channel(self.target_channel_id)
        if not channel:
            await self.bot.log_error("post_random_media", f"Missing channel {self.target_channel_id}")
            return

        tag = random.choice(TAGS)
        media_type = random.choice(["video", "image"])
        raw_file = None
        final_file = None

        try:
            if media_type == "video":
                result = await self.rg_api.search(tag, order=Order.TRENDING, count=25)
                raw_items = result.gifs if result else []
                items = [g for g in raw_items if g.id not in self.sent_ids]
                if not items:
                    await self.bot.log_error("post_random_media", f"No unused videos for tag '{tag}'")
                    return
                item = random.choice(items)
                hd_url = getattr(getattr(item, "urls", None), "hd", None)
                if not hd_url:
                    return
                raw_file = f"/tmp/{item.id}_raw.mp4"
                await self.rg_api.download(hd_url, raw_file)
                if os.path.getsize(raw_file) > MAX_SIZE_BYTES:
                    final_file = f"/tmp/{item.id}_comp.mp4"
                    await compress_video(raw_file, final_file)
                else:
                    final_file = raw_file
            else:
                result = await self.rg_api.search_image(tag, order=Order.TRENDING, count=25)
                raw_items = result.images if result else []
                items = [i for i in raw_items if i.id not in self.sent_ids]
                if not items:
                    await self.bot.log_error("post_random_media", f"No unused images for tag '{tag}'")
                    return
                item = random.choice(items)
                hd_url = getattr(getattr(item, "urls", None), "hd", None)
                if not hd_url:
                    return
                raw_file = f"/tmp/{item.id}_raw.jpg"
                await self.rg_api.download(hd_url, raw_file)
                if os.path.getsize(raw_file) > MAX_SIZE_BYTES:
                    final_file = f"/tmp/{item.id}_comp.jpg"
                    await asyncio.to_thread(compress_image, raw_file, final_file)
                else:
                    final_file = raw_file

            await channel.send(file=discord.File(final_file))
            self.sent_ids.append(item.id)
            self._save_sent_ids()
            print(f"🤖 Auto-posted {media_type} ({item.id}) from tag '{tag}'", flush=True)
        except Exception as e:
            await self.bot.log_error("post_random_media", f"tag='{tag}' type='{media_type}': {e!r}")
        finally:
            for f in (raw_file, final_file):
                if f and os.path.exists(f):
                    os.remove(f)

    @post_random_media.before_loop
    async def before_post_loop(self):
        await self.bot.wait_until_ready()

    @post_random_media.error
    async def on_post_random_media_error(self, error: Exception):
        await self.bot.log_error("post_random_media.loop", error)


async def setup(bot):
    await bot.add_cog(RedgifsAutopostPlugin(bot))