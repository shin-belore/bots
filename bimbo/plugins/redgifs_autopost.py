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
MAX_ATTEMPTS = 3
MIN_VIDEO_BYTES = 10_000
MIN_IMAGE_BYTES = 1_024
DEFAULT_TARGET_CHANNEL_ID = 1582574804484100166


def _parse_minutes(raw, default: float = 15.0) -> float:
    if raw is None:
        return default
    if isinstance(raw, (list, tuple)):
        raw = raw[0] if raw else default
    if isinstance(raw, str):
        raw = raw.strip().strip('"').strip("'").rstrip(",").strip()
    try:
        val = float(raw)
        return val if val > 0 else default
    except (TypeError, ValueError):
        return default


def _parse_channel_id(raw: str | None, default: int = DEFAULT_TARGET_CHANNEL_ID) -> int:
    if not raw:
        return default
    try:
        return int(raw.strip())
    except (TypeError, ValueError):
        return default


async def _is_valid_media(path: str | None, media_type: str) -> bool:
    if not path or not os.path.exists(path):
        return False
    size = os.path.getsize(path)
    if media_type == "video":
        if size < MIN_VIDEO_BYTES:
            return False
        proc = await asyncio.create_subprocess_exec(
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            path,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await proc.communicate()
        return proc.returncode == 0 and bool(stdout.decode(errors="ignore").strip())
    return size >= MIN_IMAGE_BYTES


class RedgifsAutopostPlugin(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.rg_api: API | None = None
        self.target_channel_id = _parse_channel_id(os.getenv("TARGET_CHANNEL_ID"))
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
        raw_minutes = os.environ.get("MINUTES_TO_POST", os.getenv("MINUTES_TO_POST", "15"))
        interval = _parse_minutes(raw_minutes, default=15.0)
        print(
            f"[redgifs_autopost] MINUTES_TO_POST raw={raw_minutes!r} -> interval={interval}m",
            flush=True,
        )
        self.post_random_media.change_interval(minutes=interval)
        self.post_random_media.start()

    async def cog_unload(self):
        self.post_random_media.cancel()
        if self.rg_api:
            await self.rg_api.close()

    async def _attempt_single_post(self, channel: discord.abc.Messageable, attempt: int) -> bool:
        assert self.rg_api is not None
        tag = random.choice(TAGS)
        media_type = random.choice(["video", "image"])
        raw_file: str | None = None
        final_file: str | None = None
        tried_ids: set[str] = set()

        try:
            if media_type == "video":
                result = await self.rg_api.search(tag, order=Order.TRENDING, count=25)
                raw_items = result.gifs if result else []
                candidates = [
                    g for g in raw_items
                    if g.id not in self.sent_ids and g.id not in tried_ids
                ]
                random.shuffle(candidates)
                if not candidates:
                    raise RuntimeError(f"No unused videos for tag '{tag}'")

                for item in candidates[:5]:
                    tried_ids.add(item.id)
                    hd_url = getattr(getattr(item, "urls", None), "hd", None)
                    if not hd_url:
                        continue

                    raw_file = f"/tmp/{item.id}_raw.mp4"
                    await self.rg_api.download(hd_url, raw_file)

                    if not await _is_valid_media(raw_file, "video"):
                        size = os.path.getsize(raw_file) if os.path.exists(raw_file) else 0
                        await self.bot.log_error(
                            "post_random_media",
                            f"Attempt {attempt}/{MAX_ATTEMPTS}: stub/invalid video ({size} bytes) for {item.id}",
                        )
                        continue

                    if os.path.getsize(raw_file) > MAX_SIZE_BYTES:
                        final_file = f"/tmp/{item.id}_comp.mp4"
                        await compress_video(raw_file, final_file)
                    else:
                        final_file = raw_file

                    if not await _is_valid_media(final_file, "video"):
                        size = os.path.getsize(final_file) if os.path.exists(final_file) else 0
                        await self.bot.log_error(
                            "post_random_media",
                            f"Attempt {attempt}/{MAX_ATTEMPTS}: compressed video invalid ({size} bytes) for {item.id}",
                        )
                        continue

                    await channel.send(file=discord.File(final_file))
                    self.sent_ids.append(item.id)
                    self._save_sent_ids()
                    print(f"🤖 Auto-posted video ({item.id}) from tag '{tag}' on attempt {attempt}", flush=True)
                    return True

                raise RuntimeError(f"All candidate videos failed validation for tag '{tag}'")

            result = await self.rg_api.search_image(tag, order=Order.TRENDING, count=25)
            raw_items = result.images if result else []
            candidates = [
                i for i in raw_items
                if i.id not in self.sent_ids and i.id not in tried_ids
            ]
            random.shuffle(candidates)
            if not candidates:
                raise RuntimeError(f"No unused images for tag '{tag}'")

            for item in candidates[:5]:
                tried_ids.add(item.id)
                hd_url = getattr(getattr(item, "urls", None), "hd", None)
                if not hd_url:
                    continue

                raw_file = f"/tmp/{item.id}_raw.jpg"
                await self.rg_api.download(hd_url, raw_file)

                if not await _is_valid_media(raw_file, "image"):
                    size = os.path.getsize(raw_file) if os.path.exists(raw_file) else 0
                    await self.bot.log_error(
                        "post_random_media",
                        f"Attempt {attempt}/{MAX_ATTEMPTS}: stub/invalid image ({size} bytes) for {item.id}",
                    )
                    continue

                if os.path.getsize(raw_file) > MAX_SIZE_BYTES:
                    final_file = f"/tmp/{item.id}_comp.jpg"
                    await asyncio.to_thread(compress_image, raw_file, final_file)
                else:
                    final_file = raw_file

                if not await _is_valid_media(final_file, "image"):
                    size = os.path.getsize(final_file) if os.path.exists(final_file) else 0
                    await self.bot.log_error(
                        "post_random_media",
                        f"Attempt {attempt}/{MAX_ATTEMPTS}: compressed image invalid ({size} bytes) for {item.id}",
                    )
                    continue

                await channel.send(file=discord.File(final_file))
                self.sent_ids.append(item.id)
                self._save_sent_ids()
                print(f"🤖 Auto-posted image ({item.id}) from tag '{tag}' on attempt {attempt}", flush=True)
                return True

            raise RuntimeError(f"All candidate images failed validation for tag '{tag}'")
        except Exception as e:
            await self.bot.log_error(
                "post_random_media",
                f"Attempt {attempt}/{MAX_ATTEMPTS} failed (tag='{tag}', type='{media_type}'): {e!r}",
            )
            return False
        finally:
            for path in {raw_file, final_file}:
                if path and os.path.exists(path):
                    try:
                        os.remove(path)
                    except OSError:
                        pass

    @tasks.loop(minutes=15.0)
    async def post_random_media(self):
        assert self.rg_api is not None
        channel = self.bot.get_channel(self.target_channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(self.target_channel_id)
            except discord.NotFound:
                await self.bot.log_error("post_random_media", f"Unknown channel {self.target_channel_id}")
                return

        if not channel:
            await self.bot.log_error("post_random_media", f"Missing channel {self.target_channel_id}")
            return

        for attempt in range(1, MAX_ATTEMPTS + 1):
            if await self._attempt_single_post(channel, attempt):
                return
            if attempt < MAX_ATTEMPTS:
                await asyncio.sleep(2 * attempt)

        await self.bot.log_error(
            "post_random_media",
            f"Exhausted all {MAX_ATTEMPTS} attempts without posting a valid media file.",
        )

    @post_random_media.before_loop
    async def before_post_loop(self):
        await self.bot.wait_until_ready()

    @post_random_media.error
    async def on_post_random_media_error(self, error: Exception):
        await self.bot.log_error("post_random_media.loop", error)


async def setup(bot):
    await bot.add_cog(RedgifsAutopostPlugin(bot))