import asyncio
import os
import re
import uuid

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands
from PIL import Image
from redgifs.aio import API
import yt_dlp

MAX_SIZE_BYTES = 48 * 1024 * 1024
X_COOKIES_FILE = os.getenv("X_COOKIES_FILE", "").strip()


async def compress_video(input_path: str, output_path: str, target_mb: int = 45):
    cmd_duration = [
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", input_path,
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd_duration, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    stdout, _ = await proc.communicate()
    raw_dur = stdout.decode().strip()
    duration = max(float(raw_dur) if raw_dur else 10.0, 1.0)

    target_total_bitrate = (target_mb * 8192) / duration
    video_bitrate = max(int(target_total_bitrate - 128), 200)

    cmd_compress = [
        "ffmpeg", "-y", "-i", input_path,
        "-c:v", "libx264", "-preset", "veryfast", "-b:v", f"{video_bitrate}k",
        "-c:a", "aac", "-b:a", "128k", output_path,
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd_compress, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
    )
    await proc.wait()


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
        "http_headers": {
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            )
        },
    }
    if X_COOKIES_FILE and os.path.exists(X_COOKIES_FILE):
        ydl_opts["cookiefile"] = X_COOKIES_FILE

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        if not info:
            return None
        filename = ydl.prepare_filename(info)
        mp4_candidate = os.path.splitext(filename)[0] + ".mp4"
        if os.path.exists(mp4_candidate):
            return mp4_candidate
        return filename if os.path.exists(filename) else None


def normalize_x_url(url: str) -> str:
    m = re.match(r"https?://(?:www\.)?(?:x|twitter)\.com/([^/]+)/status/(\d+)", url.strip())
    if not m:
        return url
    user, status_id = m.groups()
    return f"https://x.com/{user}/status/{status_id}"


class MediaGrabberPlugin(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.rg_api: API | None = None
        self.http_session: aiohttp.ClientSession | None = None

    async def cog_load(self):
        self.rg_api = API()
        await self.rg_api.login()
        self.http_session = aiohttp.ClientSession(headers={"User-Agent": "Mozilla/5.0"})

    async def cog_unload(self):
        if self.rg_api:
            await self.rg_api.close()
        if self.http_session and not self.http_session.closed:
            await self.http_session.close()

    async def extract_x_fallback(self, url: str, base_path: str) -> tuple[str | None, str | None]:
        assert self.http_session is not None
        m = re.match(r"https?://(?:www\.)?(?:x|twitter)\.com/([^/]+)/status/(\d+)", url.strip())
        if not m:
            return None, None
        user, status_id = m.groups()
        api_url = f"https://api.fxtwitter.com/{user}/status/{status_id}"

        try:
            async with self.http_session.get(api_url, timeout=15) as resp:
                if resp.status != 200:
                    await self.bot.log_error("X Fallback HTTP", f"{api_url} -> {resp.status}")
                    return None, None
                data = await resp.json()

            media = (data.get("tweet") or {}).get("media") or {}
            videos = media.get("videos") or []
            if not videos:
                await self.bot.log_error("X Fallback Empty", f"{url} -> keys={list(media.keys())}")
                return None, None

            video_url = videos[0].get("url")
            if not video_url:
                return None, None

            out_path = f"{base_path}.mp4"
            async with self.http_session.get(video_url, timeout=30) as vid_resp:
                if vid_resp.status != 200:
                    return None, None
                with open(out_path, "wb") as f:
                    f.write(await vid_resp.read())
            return out_path, "video"
        except Exception as e:
            await self.bot.log_error("X Fallback", e)
            return None, None

    async def extract_from_any_url(self, url: str) -> tuple[str | None, str | None]:
        assert self.http_session is not None and self.rg_api is not None
        uid = uuid.uuid4().hex[:10]
        base_path = f"/tmp/grab_{uid}"

        rg_match = re.search(r"redgifs\.com/(?:watch|ifr)/([a-zA-Z0-9]+)", url)
        if rg_match:
            gif_id = rg_match.group(1).lower()
            gif = await self.rg_api.get_gif(gif_id)
            if gif and gif.urls.hd:
                out_path = f"{base_path}.mp4"
                await self.rg_api.download(gif.urls.hd, out_path)
                return out_path, "video"

        try:
            async with self.http_session.head(url, allow_redirects=True, timeout=10) as resp:
                ctype = resp.headers.get("Content-Type", "").lower()
                if ctype.startswith("image/"):
                    ext = "gif" if "gif" in ctype else "jpg"
                    out_path = f"{base_path}.{ext}"
                    async with self.http_session.get(url, timeout=30) as img_resp:
                        with open(out_path, "wb") as f:
                            f.write(await img_resp.read())
                    return out_path, ("video" if ext == "gif" else "image")
                if ctype.startswith("video/"):
                    out_path = f"{base_path}.mp4"
                    async with self.http_session.get(url, timeout=30) as vid_resp:
                        with open(out_path, "wb") as f:
                            f.write(await vid_resp.read())
                    return out_path, "video"
        except Exception:
            pass

        normalized_url = normalize_x_url(url)
        is_x_url = bool(re.match(r"https?://(?:www\.)?(?:x|twitter)\.com/[^/]+/status/\d+", url.strip()))

        try:
            downloaded_path = await asyncio.to_thread(ytdlp_download_sync, normalized_url, base_path)
            if downloaded_path and os.path.exists(downloaded_path):
                ext = os.path.splitext(downloaded_path)[1].lower()
                m_type = "image" if ext in (".jpg", ".jpeg", ".png", ".webp") else "video"
                return downloaded_path, m_type
        except Exception as e:
            await self.bot.log_error("yt-dlp", f"{normalized_url}: {e}")

        if is_x_url:
            fallback_path, fallback_type = await self.extract_x_fallback(normalized_url, base_path)
            if fallback_path and os.path.exists(fallback_path):
                return fallback_path, fallback_type

        return None, None

    async def process_and_send_url(
        self, url: str, target_channel_id: int, caption: str | None = None
    ) -> tuple[bool, str]:
        raw_file = None
        final_file = None
        try:
            raw_file, media_type = await self.extract_from_any_url(url)
            if not raw_file or not os.path.exists(raw_file):
                return False, "Could not find or extract any downloadable video or image from that URL."

            if os.path.getsize(raw_file) > MAX_SIZE_BYTES:
                final_file = f"{raw_file}_comp.mp4" if media_type == "video" else f"{raw_file}_comp.jpg"
                if media_type == "video":
                    await compress_video(raw_file, final_file)
                else:
                    await asyncio.to_thread(compress_image, raw_file, final_file)
            else:
                final_file = raw_file

            if os.path.getsize(final_file) > 50 * 1024 * 1024:
                return False, "File is still over 50 MB even after compression."

            channel = self.bot.get_channel(target_channel_id) or await self.bot.fetch_channel(target_channel_id)
            await channel.send(content=caption, file=discord.File(final_file))
            return True, f"Posted {media_type} to #{channel.name}!"
        except Exception as e:
            await self.bot.log_error("process_and_send_url", e)
            return False, f"Error processing URL: {e}"
        finally:
            for f in (raw_file, final_file):
                if f and os.path.exists(f):
                    os.remove(f)

    @app_commands.command(name="grab", description="Extract, compress, and post a video or image from any URL")
    @app_commands.describe(
        url="Paste the webpage or direct media URL here",
        caption="Optional message to post alongside the video or image",
    )
    async def grab_url(self, interaction: discord.Interaction, url: str, caption: str | None = None):
        await interaction.response.defer(thinking=True, ephemeral=True)
        clean_match = re.search(r"https?://[^\s'\"<>]+", url.strip())
        if not clean_match:
            await self.bot.log_error("/grab", f"Invalid URL: {url!r}", message=interaction.message)
            return await interaction.followup.send("❌ Please provide a valid `http://` or `https://` URL.", ephemeral=True)

        target_id = int(os.getenv("TARGET_CHANNEL_ID", "1575384732747960320"))
        success, msg = await self.process_and_send_url(clean_match.group(0), target_id, caption=caption)
        if not success:
            await self.bot.log_error("/grab", f"{clean_match.group(0)}: {msg}")
        await interaction.followup.send(f"{'✅' if success else '❌'} {msg}", ephemeral=True)


async def setup(bot):
    await bot.add_cog(MediaGrabberPlugin(bot))