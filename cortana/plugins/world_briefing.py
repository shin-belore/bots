import os
import json
import asyncio
import xml.etree.ElementTree as ET
from pathlib import Path
from datetime import datetime, timezone

import aiohttp
import discord
from discord.ext import commands, tasks
from google.genai import types

import personality

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
BRIEFING_FILE = DATA_DIR / "world_briefing.json"

# 2 calls/day = ~60 calls/month on the Gemini Free Tier
REFRESH_HOURS = 12

RSS_FEEDS: dict[str, list[str]] = {
    "World": [
        "https://feeds.bbci.co.uk/news/world/rss.xml",
        "https://www.aljazeera.com/xml/rss/all.xml",
    ],
    "Tech & AI": [
        "https://feeds.arstechnica.com/arstechnica/technology-lab",
        "https://www.theverge.com/rss/index.xml",
    ],
    "Gaming": [
        "https://www.pcgamer.com/rss/",
        "https://www.rockpapershotgun.com/feed",
    ],
}

BRIEFING_PROMPT = (
    "Summarize the following raw RSS headlines into 6 to 8 crisp, casual bullet points "
    "across World, Tech/AI, and Gaming so you have ambient awareness of what's going on today. "
    "Keep each bullet under 140 characters, skip clickbait or fluff, and write in plain text "
    "(no JSON, no intro or outro).\n\n"
    "{headlines}"
)


class WorldBriefingPlugin(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self._lock = asyncio.Lock()
        self._summary: str = ""
        self._updated_at: str = ""
        self._load_sync()

    def _load_sync(self) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        if not BRIEFING_FILE.exists():
            return
        try:
            data = json.loads(BRIEFING_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self._summary = str(data.get("summary", "")).strip()
                self._updated_at = str(data.get("updated_at", "")).strip()
        except (OSError, json.JSONDecodeError):
            pass

    def _save_sync(self) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        tmp_path = BRIEFING_FILE.with_suffix(".json.tmp")
        payload = json.dumps(
            {"updated_at": self._updated_at, "summary": self._summary},
            indent=2,
            ensure_ascii=False,
        )
        tmp_path.write_text(payload, encoding="utf-8")
        os.replace(tmp_path, BRIEFING_FILE)

    def format_context_block(self) -> str:
        if not self._summary:
            return ""
        stamp = f" (updated {self._updated_at})" if self._updated_at else ""
        return (
            f"[Ambient world, tech & gaming headlines you read today{stamp} — "
            f"use naturally only if relevant, don't force news into casual chat:]\n"
            f"{self._summary}"
        )

    @staticmethod
    def _parse_rss_titles(xml_text: str, limit: int = 5) -> list[str]:
        titles: list[str] = []
        try:
            root = ET.fromstring(xml_text)
        except ET.ParseError:
            return titles

        # Standard RSS <item><title>
        for item in root.findall(".//item"):
            title_el = item.find("title")
            if title_el is not None and title_el.text:
                clean = " ".join(title_el.text.split()).strip()
                if clean:
                    titles.append(clean)
                if len(titles) >= limit:
                    return titles

        # Atom <entry><title> fallback
        for entry in root.findall(".//{http://www.w3.org/2005/Atom}entry"):
            title_el = entry.find("{http://www.w3.org/2005/Atom}title")
            if title_el is not None and title_el.text:
                clean = " ".join(title_el.text.split()).strip()
                if clean:
                    titles.append(clean)
                if len(titles) >= limit:
                    return titles

        return titles

    async def _fetch_all_headlines(self) -> str:
        headers = {"User-Agent": "Mozilla/5.0 (compatible; CortanaBot/1.0)"}
        timeout = aiohttp.ClientTimeout(total=10.0)
        sections: list[str] = []

        async with aiohttp.ClientSession(headers=headers, timeout=timeout) as session:
            for category, urls in RSS_FEEDS.items():
                cat_titles: list[str] = []
                for url in urls:
                    try:
                        async with session.get(url) as resp:
                            if resp.status != 200:
                                continue
                            raw_xml = await resp.text(errors="ignore")
                            cat_titles.extend(self._parse_rss_titles(raw_xml, limit=4))
                    except Exception:
                        continue

                # Deduplicate while preserving order
                unique_titles = list(dict.fromkeys(cat_titles))[:6]
                if unique_titles:
                    bullets = "\n".join(f"- {t}" for t in unique_titles)
                    sections.append(f"### {category}\n{bullets}")

        return "\n\n".join(sections)

    async def refresh_briefing(self) -> bool:
        async with self._lock:
            raw_headlines = await self._fetch_all_headlines()
            if not raw_headlines:
                return False

            prompt = BRIEFING_PROMPT.format(headlines=raw_headlines[:6000])
            try:
                response = await self.bot.generate_with_retry(
                    contents=[types.Content(role="user", parts=[types.Part.from_text(text=prompt)])],
                    config=types.GenerateContentConfig(
                        system_instruction="You are a concise news summarizer. Output plain bullet points only.",
                        temperature=0.3,
                    ),
                )
            except Exception as e:
                await self.bot.log_error("World Briefing Refresh", e)
                return False

            summary = (response.text or "").strip()
            if not summary:
                return False

            self._summary = summary[:1500]
            self._updated_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            await asyncio.to_thread(self._save_sync)
            print(f"[World Briefing] Refreshed at {self._updated_at}", flush=True)
            return True

    @tasks.loop(hours=REFRESH_HOURS)
    async def scheduled_briefing_loop(self):
        # Skip immediate refresh on restart if our cached file is less than 6 hours old
        if self._updated_at:
            try:
                last_dt = datetime.strptime(self._updated_at, "%Y-%m-%d %H:%M UTC").replace(tzinfo=timezone.utc)
                age_hours = (datetime.now(timezone.utc) - last_dt).total_seconds() / 3600.0
                if age_hours < 6.0:
                    return
            except ValueError:
                pass
        await self.refresh_briefing()

    @scheduled_briefing_loop.before_loop
    async def before_briefing_loop(self):
        await self.bot.wait_until_ready()

    async def cog_load(self):
        self.scheduled_briefing_loop.start()

    def cog_unload(self):
        self.scheduled_briefing_loop.cancel()

    @commands.command(name="briefing")
    async def show_briefing(self, ctx: commands.Context):
        """Show the current world, tech & gaming headlines Cortana read today."""
        if not self._summary:
            await ctx.reply("I haven't pulled today's headlines yet.", mention_author=False)
            return
        await ctx.reply(
            f"**Today's Briefing** *(updated {self._updated_at})*:\n{self._summary}",
            mention_author=False,
        )

    @commands.command(name="refreshnews")
    async def force_refresh_news(self, ctx: commands.Context):
        """Owner-only command to force an immediate RSS news briefing refresh."""
        if personality.OWNER_USER_ID is None or ctx.author.id != personality.OWNER_USER_ID:
            return
        async with ctx.typing():
            ok = await self.refresh_briefing()
        if ok:
            await ctx.reply(f"Updated my headlines:\n{self._summary}", mention_author=False)
        else:
            await ctx.reply("Couldn't pull RSS feeds right now—check error logs.", mention_author=False)


async def setup(bot):
    await bot.add_cog(WorldBriefingPlugin(bot))