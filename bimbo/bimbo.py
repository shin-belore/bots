import os
import sys
import re
import glob
import uuid
import random
import asyncio
import aiohttp
from collections import deque
import discord
from discord import app_commands
from discord.ext import commands, tasks
from PIL import Image, ImageStat
from redgifs.aio import API
from redgifs.enums import Order
import yt_dlp
import json

# --- CONFIGURATION ---
TARGET_CHANNEL_ID = 1582574804484100166  # Replace with your channel ID
POST_INTERVAL_MINUTES = 360  # How often (in minutes) to auto-post random media
TASK_TIMEOUT_SECONDS = 180  # Max seconds (3 mins) for downloading/compressing media
TAGS = ["peeing", "panty peel", "girlcock", "upskirt", "asshole", "phat ass", "caption", "gooned", "ahegao"]
MAX_SIZE_BYTES = 48 * 1024 * 1024  # 48 MB buffer for 50 MB server limit
GUILD_ID = 1582568428768858174  # Replace with your Discord Server ID
ERROR_CHANNEL_ID = 1582568430731661509  # Replace with your private error log channel ID
TOP_RATED_COUNT = 50 # The 50 highest rated media

def log_error(context: str, err: Exception | str):
    msg = f"❌ [{context}] {err}"
    print(msg, file=sys.stderr, flush=True)

    bot_ref = globals().get("bot")
    if bot_ref and getattr(bot_ref, "loop", None) and bot_ref.loop.is_running():
        async def _send_err():
            try:
                if ERROR_CHANNEL_ID and ERROR_CHANNEL_ID != TARGET_CHANNEL_ID:
                    ch = bot_ref.get_channel(ERROR_CHANNEL_ID) or await bot_ref.fetch_channel(ERROR_CHANNEL_ID)
                    if ch:
                        await ch.send(f"`{msg[:1900]}`")
            except Exception as send_err:
                print(f"⚠️ [log_error.discord] {repr(send_err)}", file=sys.stderr, flush=True)

        bot_ref.loop.create_task(_send_err())

def cleanup_temp_pattern(pattern: str):
    for path in glob.glob(pattern):
        try:
            if os.path.isfile(path):
                os.remove(path)
        except OSError:
            pass

def validate_image(file_path: str) -> tuple[bool, str]:
    if not file_path or not os.path.exists(file_path):
        return False, "Image file does not exist."
    if os.path.getsize(file_path) < 1024:  # Under 1 KB is almost certainly corrupt/HTML
        return False, "Image file is too small or empty."

    try:
        # 1. Verify file headers and structure aren't truncated/corrupted
        with Image.open(file_path) as img:
            img.verify()

        # 2. Re-open to check dimensions and ensure it isn't a solid blank/black frame
        with Image.open(file_path) as img:
            width, height = img.size
            if width <= 0 or height <= 0:
                return False, f"Invalid image dimensions ({width}x{height})."

            # Check grayscale pixel standard deviation (0.0 = completely solid single color)
            gray = img.convert("L")
            stat = ImageStat.Stat(gray)
            if stat.stddev[0] < 1.0:
                return False, "Image appears to be completely blank or a solid single color."

        return True, "OK"
    except Exception as e:
        return False, f"Corrupted or unreadable image ({e})."

async def validate_video(file_path: str) -> tuple[bool, str]:
    if not file_path or not os.path.exists(file_path):
        return False, "Video file does not exist."
    if os.path.getsize(file_path) < 10 * 1024:  # Under 10 KB is almost certainly corrupt/HTML
        return False, "Video file is too small or empty."

    cmd = [
        "ffprobe", "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=codec_name,width,height,nb_frames:format=duration",
        "-of", "json",
        file_path
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    stdout, stderr = await proc.communicate()
    if proc.returncode != 0:
        return False, f"ffprobe failed: {stderr.decode().strip()[:120]}"

    try:
        data = json.loads(stdout.decode())
        streams = data.get("streams", [])
        if not streams:
            return False, "No video stream found (audio-only or corrupted file)."

        stream = streams[0]
        width = int(stream.get("width") or 0)
        height = int(stream.get("height") or 0)
        duration = float(data.get("format", {}).get("duration") or 0)

        if width <= 0 or height <= 0:
            return False, f"Invalid video dimensions ({width}x{height})."
        if duration <= 0.1:
            return False, f"Video duration too short ({duration}s)."

        return True, "OK"
    except Exception as e:
        return False, f"Metadata parse error: {e}"

async def compress_video(input_path: str, output_path: str, target_mb: int = 45):
    cmd_duration = [
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", input_path
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd_duration, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        stdout, _ = await proc.communicate()
    except asyncio.CancelledError:
        proc.kill()
        await proc.wait()
        raise

    raw_dur = stdout.decode().strip()
    duration = max(float(raw_dur) if raw_dur else 10.0, 1.0)

    target_total_bitrate = (target_mb * 8192) / duration
    video_bitrate = max(int(target_total_bitrate - 128), 200)

    cmd_compress = [
        "ffmpeg", "-y", "-i", input_path,
        "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
        "-b:v", f"{video_bitrate}k",
        "-c:a", "aac", "-b:a", "128k",
        "-movflags", "+faststart",
        output_path
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd_compress, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
    )
    try:
        await proc.wait()
    except asyncio.CancelledError:
        proc.kill()
        await proc.wait()
        raise


def compress_image(input_path: str, output_path: str):
    with Image.open(input_path) as img:
        if img.mode in ("RGBA", "P"):
            img = img.convert("RGB")
        img.thumbnail((2560, 2560))
        img.save(output_path, format="JPEG", quality=85, optimize=True)

def ytdlp_download_sync(url: str, base_path: str) -> str | None:
    ydl_opts = {
        "outtmpl": f"{base_path}.%(ext)s",
        "format": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 20,  # <-- Prevents stalled network reads
    }
    final_path = None
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
            if not info:
                return None
            filename = ydl.prepare_filename(info)
            mp4_candidate = os.path.splitext(filename)[0] + ".mp4"
            if os.path.exists(mp4_candidate):
                final_path = mp4_candidate
            elif os.path.exists(filename):
                final_path = filename
            return final_path
    finally:
        # Remove any unmerged stream fragments (.f137.mp4, .m4a, .part, .ytdl)
        for leftover in glob.glob(f"{base_path}*"):
            if leftover != final_path and os.path.isfile(leftover):
                try:
                    os.remove(leftover)
                except OSError:
                    pass


async def extract_from_any_url(url: str, session: aiohttp.ClientSession, bot_instance: "AutoRedgifsBot") -> tuple[str | None, str | None]:
    uid = uuid.uuid4().hex[:10]
    base_path = f"/tmp/grab_{uid}"

    try:
        # 1. RedGIFs URL
        rg_match = re.search(r"redgifs\.com/(?:watch|ifr)/([a-zA-Z0-9]+)", url)
        if rg_match:
            gif_id = rg_match.group(1).lower()
            gif = await bot_instance.run_rg_call(lambda api: api.get_gif(gif_id))
            if gif and gif.urls.hd:
                out_path = f"{base_path}.mp4"
                await bot_instance.run_rg_call(lambda api: api.download(gif.urls.hd, out_path))
                return out_path, "video"

        # 2. Direct Media URL
        try:
            async with session.head(url, allow_redirects=True, timeout=10) as resp:
                ctype = resp.headers.get("Content-Type", "").lower()
                if ctype.startswith("image/"):
                    ext = "gif" if "gif" in ctype else "jpg"
                    out_path = f"{base_path}.{ext}"
                    async with session.get(url) as img_resp:
                        with open(out_path, "wb") as f:
                            f.write(await img_resp.read())
                    return out_path, ("video" if ext == "gif" else "image")
                elif ctype.startswith("video/"):
                    out_path = f"{base_path}.mp4"
                    async with session.get(url) as vid_resp:
                        with open(out_path, "wb") as f:
                            f.write(await vid_resp.read())
                    return out_path, "video"
        except Exception:
            cleanup_temp_pattern(f"{base_path}*")

        # 3. Webpage via yt-dlp
        try:
            downloaded_path = await asyncio.to_thread(ytdlp_download_sync, url, base_path)
            if downloaded_path and os.path.exists(downloaded_path):
                ext = os.path.splitext(downloaded_path)[1].lower()
                m_type = "image" if ext in (".jpg", ".jpeg", ".png", ".webp") else "video"
                return downloaded_path, m_type
        except Exception as e:
            print(f"[Error] yt-dlp extraction failed for {url}: {e}")

        cleanup_temp_pattern(f"{base_path}*")
        return None, None

    except Exception:
        cleanup_temp_pattern(f"{base_path}*")
        raise

class AutoRedgifsBot(commands.Bot):
    def __init__(self):
        super().__init__(command_prefix=commands.when_mentioned, intents=discord.Intents.default())
        self.rg_api = None
        self.rg_logged_in = False
        self._rg_lock = asyncio.Lock()
        self.http_session = None
        self.sent_ids = deque(maxlen=600)

    async def ensure_rg_login(self, force: bool = False):
        async with self._rg_lock:
            if self.rg_api and self.rg_logged_in and not force:
                return
            if self.rg_api:
                try:
                    await self.rg_api.close()
                except Exception:
                    pass
            self.rg_api = API()
            await self.rg_api.login()
            self.rg_logged_in = True
            print("🔑 RedGIFs API session authenticated.", flush=True)

    async def run_rg_call(self, fn):
        if not self.rg_api or not self.rg_logged_in:
            await self.ensure_rg_login(force=True)
        try:
            return await fn(self.rg_api)
        except Exception as e:
            err_str = str(e).lower()
            if any(k in err_str for k in ("401", "403", "unauthorized", "token", "login", "not logged")):
                print(f"⚠️ RedGIFs auth error ({e}), refreshing token...", flush=True)
                await self.ensure_rg_login(force=True)
                return await fn(self.rg_api)
            raise

    async def setup_hook(self):
        # Wipe any leftover /tmp files from a prior crash or OOM restart
        for pattern in ("/tmp/grab_*", "/tmp/*_raw.*", "/tmp/*_comp.*"):
            cleanup_temp_pattern(pattern)

        try:
            await self.ensure_rg_login(force=True)
        except Exception as e:
            log_error("setup_hook.rg_login", repr(e))

        self.http_session = aiohttp.ClientSession(headers={"User-Agent": "Mozilla/5.0"})

        # Instant guild sync so parameter pill boxes appear immediately
        guild = discord.Object(id=GUILD_ID)
        self.tree.copy_global_to(guild=guild)
        await self.tree.sync(guild=guild)

        # Uncomment to update the pillbox, then do a cmd + r in discord
        #self.tree.clear_commands(guild=None)
        #await self.tree.sync()

        self.post_random_media.start()

    async def close(self):
        self.post_random_media.cancel()
        if self.rg_api:
            try:
                await self.rg_api.close()
            except Exception:
                pass
        if self.http_session:
            await self.http_session.close()
        await super().close()

    async def process_and_send_url(self, url: str, caption: str | None = None) -> tuple[bool, str]:
        raw_file = None
        final_file = None

        try:
            raw_file, media_type = await extract_from_any_url(url, self.http_session, self)
            if not raw_file or not os.path.exists(raw_file):
                return False, "Could not find or extract any downloadable video or image from that URL."

            if os.path.getsize(raw_file) > MAX_SIZE_BYTES:
                print(f"[/grab] Compressing {media_type} over 48 MB...")
                if media_type == "video":
                    final_file = f"{raw_file}_comp.mp4"
                    await compress_video(raw_file, final_file)
                else:
                    final_file = f"{raw_file}_comp.jpg"
                    await asyncio.to_thread(compress_image, raw_file, final_file)
            else:
                final_file = raw_file

            if os.path.getsize(final_file) > 50 * 1024 * 1024:
                return False, "File is still over 50 MB even after compression."

            if media_type == "video":
                is_valid, reason = await validate_video(final_file)
                if not is_valid:
                    return False, f"Downloaded video was blank or corrupted ({reason})."
            else:
                is_valid, reason = await asyncio.to_thread(validate_image, final_file)
                if not is_valid:
                    return False, f"Downloaded image was blank or corrupted ({reason})."

            channel = self.get_channel(TARGET_CHANNEL_ID) or await self.fetch_channel(TARGET_CHANNEL_ID)
            await channel.send(content=caption, file=discord.File(final_file))
            return True, f"Posted {media_type} to #{channel.name}!"

        except Exception as e:
            return False, f"Error processing URL: {e}"
        finally:
            for f in (raw_file, final_file):
                if f and os.path.exists(f):
                    os.remove(f)

    @tasks.loop(minutes=POST_INTERVAL_MINUTES)
    async def post_random_media(self):
        try:
            await asyncio.wait_for(self._run_random_media_once(), timeout=TASK_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            log_error("post_random_media", f"Timed out after {TASK_TIMEOUT_SECONDS}s (download or compression hung).")

    async def _run_random_media_once(self):
        channel = self.get_channel(TARGET_CHANNEL_ID) or await self.fetch_channel(TARGET_CHANNEL_ID)
        if not channel:
            log_error("post_random_media", f"Could not access channel {TARGET_CHANNEL_ID}")
            return

        tag = random.choice(TAGS)
        media_type = random.choice(["video", "image"])
        raw_file = None
        final_file = None

        try:
            if media_type == "video":
                result = await self.run_rg_call(lambda api: api.search(tag, order=Order.TOP28, count=TOP_RATED_COUNT))
                raw_items = result.gifs if result else []
                items = [g for g in raw_items if g.id not in self.sent_ids]
                if not items:
                    log_error("post_random_media", f"No unused videos found for tag '{tag}' (total={len(raw_items)})")
                    return

                # Sort by likes descending and pick the highest-rated unused item
                items.sort(key=lambda x: getattr(x, "likes", 0) or 0, reverse=True)
                item = items[0]

                hd_url = getattr(getattr(item, "urls", None), "hd", None)
                if not hd_url:
                    log_error("post_random_media", f"Video '{item.id}' for tag '{tag}' has no HD URL")
                    return

                raw_file = f"/tmp/{item.id}_raw.mp4"
                await self.run_rg_call(lambda api: api.download(hd_url, raw_file))

                if os.path.getsize(raw_file) > MAX_SIZE_BYTES:
                    print(f"[post_random_media] Compressing video {item.id} over 48 MB...", flush=True)
                    final_file = f"/tmp/{item.id}_comp.mp4"
                    await compress_video(raw_file, final_file)
                else:
                    final_file = raw_file
            else:
                result = await self.run_rg_call(lambda api: api.search_image(tag, order=Order.TOP28, count=TOP_RATED_COUNT))
                raw_items = result.images if result else []
                items = [i for i in raw_items if i.id not in self.sent_ids]
                if not items:
                    log_error("post_random_media", f"No unused images found for tag '{tag}' (total={len(raw_items)})")
                    return

                # Sort by likes descending and pick the highest-rated unused item
                items.sort(key=lambda x: getattr(x, "likes", 0) or 0, reverse=True)
                item = items[0]

                hd_url = getattr(getattr(item, "urls", None), "hd", None)
                if not hd_url:
                    log_error("post_random_media", f"Image '{item.id}' for tag '{tag}' has no HD URL")
                    return

                raw_file = f"/tmp/{item.id}_raw.jpg"
                await self.run_rg_call(lambda api: api.download(hd_url, raw_file))

                if os.path.getsize(raw_file) > MAX_SIZE_BYTES:
                    print(f"[post_random_media] Compressing image {item.id} over 48 MB...", flush=True)
                    final_file = f"/tmp/{item.id}_comp.jpg"
                    await asyncio.to_thread(compress_image, raw_file, final_file)
                else:
                    final_file = raw_file

            if not final_file or not os.path.exists(final_file):
                log_error("post_random_media", f"Output file missing for item '{item.id}' (tag '{tag}')")
                return

            if os.path.getsize(final_file) > 50 * 1024 * 1024:
                log_error("post_random_media", f"File for '{item.id}' still exceeds 50 MB after compression")
                return

            if media_type == "video":
                is_valid, reason = await validate_video(final_file)
                if not is_valid:
                    log_error("post_random_media", f"Skipped blank/corrupt video '{item.id}' (tag '{tag}'): {reason}")
                    return
            else:
                is_valid, reason = await asyncio.to_thread(validate_image, final_file)
                if not is_valid:
                    log_error("post_random_media", f"Skipped blank/corrupt image '{item.id}' (tag '{tag}'): {reason}")
                    return

            await channel.send(file=discord.File(final_file))
            self.sent_ids.append(item.id)
            print(f"🤖 Auto-posted {media_type} ({item.id}) from tag '{tag}'", flush=True)

        except asyncio.CancelledError:
            # Re-raise so asyncio.wait_for knows cancellation completed after finally cleanup
            raise
        except Exception as e:
            log_error("post_random_media", f"tag='{tag}' type='{media_type}': {repr(e)}")
        finally:
            for f in (raw_file, final_file):
                if f and os.path.exists(f):
                    os.remove(f)


    @post_random_media.error
    async def on_post_random_media_error(self, error: Exception):
        log_error("post_random_media.loop", repr(error))

    @post_random_media.before_loop
    async def before_post_loop(self):
        await self.wait_until_ready()

bot = AutoRedgifsBot()

@bot.tree.command(name="grab", description="Extract, compress, and post a video or image from any URL")
@app_commands.describe(
    url="Webpage or direct media URL",
    caption="Optional caption"
)
async def grab_url(
    interaction: discord.Interaction,
    url: str,
    caption: str | None = None
):
    await interaction.response.defer(thinking=True, ephemeral=True)

    clean_match = re.search(r"https?://[^\s'\"<>]+", url.strip())
    if not clean_match:
        log_error("/grab", f"Invalid URL from user {interaction.user.id}: {url!r}")
        return await interaction.followup.send(
            "❌ Please provide a valid `http://` or `https://` URL.",
            ephemeral=True
        )

    clean_url = clean_match.group(0)
    try:
        success, msg = await asyncio.wait_for(
            bot.process_and_send_url(clean_url, caption=caption),
            timeout=TASK_TIMEOUT_SECONDS
        )
    except asyncio.TimeoutError:
        success = False
        msg = f"Timed out after {TASK_TIMEOUT_SECONDS}s (file was too large or download/compression took too long)."

    if not success:
        log_error("/grab", f"url={clean_url!r} user={interaction.user.id}: {msg}")
    else:
        print(f"✅ [/grab] user={interaction.user.id}: {msg}", flush=True)

    await interaction.followup.send(
        f"{'✅' if success else '❌'} {msg}",
        ephemeral=True
    )

bot.run(os.environ["DISCORD_TOKEN"])