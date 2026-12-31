import os
import sqlite3
import asyncio
from pathlib import Path
from datetime import datetime, timezone

import discord
from discord.ext import commands, tasks
from google.genai import types

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
DB_PATH = DATA_DIR / "cortana_memory.db"

# 6 calls/day = ~180 calls/month (well within Gemini Free Tier limits)
DIGEST_INTERVAL_HOURS = 4
MAX_RAW_BUFFER_MESSAGES = 80
MAX_PERSISTED_TURNS_PER_CHANNEL = 15

# Optional comma-separated channel IDs to ignore in .env (e.g., staff/log channels)
IGNORED_CHANNEL_IDS = {
    int(cid.strip())
    for cid in os.getenv("MEMORY_IGNORED_CHANNEL_IDS", "").split(",")
    if cid.strip().isdigit()
}
if os.getenv("ERROR_LOG_CHANNEL_ID", "").strip().isdigit():
    IGNORED_CHANNEL_IDS.add(int(os.getenv("ERROR_LOG_CHANNEL_ID").strip()))


class ServerMemoryPlugin(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self._lock = asyncio.Lock()
        self._init_db_sync()

    PREF_CUES = (
        "i love ", "i hate ", "my favorite ", "i'm into ", "im into ", "i like "
        "i prefer ", "i dislike ", "i don't like ", "i dont like ", "i cant stand ",
    )

    def _save_user_fact_sync(self, user_id: int, fact: str) -> None:
        cleaned = " ".join(fact.lower().split()).strip(" .!?,")
        if not cleaned or len(cleaned) > 200:
            return
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO user_profiles (user_id, fact, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(user_id, fact) DO UPDATE SET updated_at = excluded.updated_at
                """,
                (user_id, cleaned, now_iso),
            )
            conn.execute(
                """
                DELETE FROM user_profiles
                WHERE user_id = ?
                  AND id NOT IN (
                      SELECT id FROM user_profiles
                      WHERE user_id = ?
                      ORDER BY id DESC
                      LIMIT 25
                  )
                """,
                (user_id, user_id),
            )

    async def capture_preferences_from_message(self, user_id: int, text: str) -> None:
        lowered = f" {text.lower()} "
        if not any(cue in lowered for cue in self.PREF_CUES):
            return
        # Store the concise clause containing the preference cue
        for raw_part in text.replace("\n", ". ").split("."):
            part = raw_part.strip()
            if part and any(cue in f" {part.lower()} " for cue in self.PREF_CUES):
                async with self._lock:
                    await asyncio.to_thread(self._save_user_fact_sync, user_id, part)
                break

    def format_user_profile(self, user_id: int) -> str:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT fact FROM user_profiles
                WHERE user_id = ?
                ORDER BY id DESC
                LIMIT 12
                """,
                (user_id,),
            ).fetchall()
        if not rows:
            return ""
        bullets = "\n".join(f"- {r['fact']}" for r in reversed(rows))
        return f"[Saved preferences for this speaker:]\n{bullets}"

    @commands.command(name="remember")
    async def remember_fact(self, ctx: commands.Context, *, fact: str):
        """Save a personal preference or note to SQLite."""
        async with self._lock:
            await asyncio.to_thread(self._save_user_fact_sync, ctx.author.id, fact)
        await ctx.reply("Got it—saved that to your profile.", mention_author=False)

    def _connect(self) -> sqlite3.Connection:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    def _init_db_sync(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS chat_turns (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    channel_id INTEGER NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_chat_turns_channel
                    ON chat_turns(channel_id, id DESC);

                CREATE TABLE IF NOT EXISTS ambient_buffer (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL,
                    channel_id INTEGER NOT NULL,
                    channel_name TEXT NOT NULL,
                    author_name TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS server_digests (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL,
                    summary TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS bot_actions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER,
                    channel_id INTEGER,
                    summary TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS user_profiles (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    fact TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(user_id, fact)
                );
                CREATE INDEX IF NOT EXISTS idx_user_profiles_user
                    ON user_profiles(user_id, id DESC);
                """
            )

    # --- 1. Persistent Chat History Across Restarts ---

    def _save_turn_sync(self, channel_id: int, role: str, content: str) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO chat_turns (channel_id, role, content, created_at) VALUES (?, ?, ?, ?)",
                (channel_id, role, content[:4000], now_iso),
            )
            # Keep only the most recent N turns per channel
            conn.execute(
                """
                DELETE FROM chat_turns
                WHERE channel_id = ?
                  AND id NOT IN (
                      SELECT id FROM chat_turns
                      WHERE channel_id = ?
                      ORDER BY id DESC
                      LIMIT ?
                  )
                """,
                (channel_id, channel_id, MAX_PERSISTED_TURNS_PER_CHANNEL),
            )

    def _load_turns_sync(self, channel_id: int) -> list[tuple[str, str]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT role, content FROM (
                    SELECT id, role, content
                    FROM chat_turns
                    WHERE channel_id = ?
                    ORDER BY id DESC
                    LIMIT ?
                ) ORDER BY id ASC
                """,
                (channel_id, MAX_PERSISTED_TURNS_PER_CHANNEL),
            ).fetchall()
        return [(r["role"], r["content"]) for r in rows]

    async def save_turn(self, channel_id: int, role: str, content: str) -> None:
        if not content:
            return
        async with self._lock:
            await asyncio.to_thread(self._save_turn_sync, channel_id, role, content)

    async def hydrate_channel_history(self, channel_id: int) -> None:
        """Populate in-memory deque from SQLite if empty (e.g., right after bot restart)."""
        if self.bot.chat_histories[channel_id]:
            return
        rows = await asyncio.to_thread(self._load_turns_sync, channel_id)
        for role, text in rows:
            self.bot.chat_histories[channel_id].append(
                types.Content(role=role, parts=[types.Part.from_text(text=text)])
            )

    # --- 2. Self-Action Log (Welcomes, Watchdog Follow-Ups) ---

    def _log_action_sync(self, guild_id: int | None, channel_id: int | None, summary: str) -> None:
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO bot_actions (guild_id, channel_id, summary, created_at) VALUES (?, ?, ?, ?)",
                (guild_id, channel_id, summary[:300], now_iso),
            )
            conn.execute(
                "DELETE FROM bot_actions WHERE id NOT IN (SELECT id FROM bot_actions ORDER BY id DESC LIMIT 30)"
            )

    async def log_bot_action(self, summary: str, guild_id: int | None = None, channel_id: int | None = None) -> None:
        async with self._lock:
            await asyncio.to_thread(self._log_action_sync, guild_id, channel_id, summary)

    # --- 3. Ambient Cross-Channel Recording & Periodic Digest ---

    def _buffer_ambient_sync(
        self, guild_id: int, channel_id: int, channel_name: str, author_name: str, content: str
    ) -> None:
        now_iso = datetime.now(timezone.utc).strftime("%H:%M UTC")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO ambient_buffer (guild_id, channel_id, channel_name, author_name, content, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (guild_id, channel_id, channel_name, author_name, content[:260], now_iso),
            )
            # Cap buffer size per guild so a chatty hour never blows up prompt tokens
            conn.execute(
                """
                DELETE FROM ambient_buffer
                WHERE guild_id = ?
                  AND id NOT IN (
                      SELECT id FROM ambient_buffer
                      WHERE guild_id = ?
                      ORDER BY id DESC
                      LIMIT ?
                  )
                """,
                (guild_id, guild_id, MAX_RAW_BUFFER_MESSAGES),
            )

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or not message.guild:
            return
        if message.channel.id in IGNORED_CHANNEL_IDS:
            return
        if message.content.startswith(str(self.bot.command_prefix)):
            return

        clean = " ".join((message.content or "").split()).strip()
        if not clean and message.attachments:
            clean = f"[attachment: {message.attachments[0].filename}]"
        if not clean:
            return

        channel_name = getattr(message.channel, "name", "channel")
        await asyncio.to_thread(
            self._buffer_ambient_sync,
            message.guild.id,
            message.channel.id,
            channel_name,
            message.author.display_name,
            clean,
        )

    def _pop_ambient_for_digest_sync(self) -> dict[int, list[sqlite3.Row]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, guild_id, channel_name, author_name, content, created_at FROM ambient_buffer ORDER BY id ASC"
            ).fetchall()
            if rows:
                conn.execute("DELETE FROM ambient_buffer")
        grouped: dict[int, list[sqlite3.Row]] = {}
        for r in rows:
            grouped.setdefault(r["guild_id"], []).append(r)
        return grouped

    def _save_digest_sync(self, guild_id: int, summary: str) -> None:
        now_iso = datetime.now(timezone.utc).strftime("%b %d %H:%M UTC")
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO server_digests (guild_id, summary, created_at) VALUES (?, ?, ?)",
                (guild_id, summary[:1200], now_iso),
            )
            conn.execute(
                """
                DELETE FROM server_digests
                WHERE guild_id = ?
                  AND id NOT IN (
                      SELECT id FROM server_digests
                      WHERE guild_id = ?
                      ORDER BY id DESC
                      LIMIT 25
                  )
                """,
                (guild_id, guild_id),
            )

    async def summarize_server_activity(self) -> int:
        async with self._lock:
            grouped = await asyncio.to_thread(self._pop_ambient_for_digest_sync)

        created = 0
        for guild_id, rows in grouped.items():
            if len(rows) < 3:
                continue
            transcript = "\n".join(
                f"[{r['created_at']} #{r['channel_name']}] {r['author_name']}: {r['content']}"
                for r in rows[-60:]
            )
            prompt = (
                "Summarize what happened in this Discord server batch into 2 to 4 brief, casual bullet points "
                "(topics discussed, games played, notable moments, who was hanging out). "
                "Keep each bullet under 140 characters, plain text only.\n\n"
                f"{transcript[:5000]}"
            )
            try:
                resp = await self.bot.generate_with_retry(
                    contents=[types.Content(role="user", parts=[types.Part.from_text(text=prompt)])],
                    config=types.GenerateContentConfig(
                        system_instruction="Summarize Discord server activity concisely in plain bullet points.",
                        temperature=0.3,
                    ),
                )
                summary = (resp.text or "").strip()
                if summary:
                    await asyncio.to_thread(self._save_digest_sync, guild_id, summary)
                    created += 1
            except Exception as e:
                await self.bot.log_error("Server Memory Digest", e)
        return created

    def _get_context_sync(self, guild_id: int | None) -> str:
        sections: list[str] = []
        with self._connect() as conn:
            if guild_id is not None:
                digests = conn.execute(
                    """
                    SELECT summary, created_at FROM (
                        SELECT id, summary, created_at
                        FROM server_digests
                        WHERE guild_id = ?
                        ORDER BY id DESC
                        LIMIT 4
                    ) ORDER BY id ASC
                    """,
                    (guild_id,),
                ).fetchall()
                if digests:
                    digest_lines = "\n".join(f"[{d['created_at']}]\n{d['summary']}" for d in digests)
                    sections.append(
                        "[Recent cross-channel server chronicle — what's been happening in the server:]\n"
                        + digest_lines
                    )

            actions = conn.execute(
                """
                SELECT summary, created_at FROM (
                    SELECT id, summary, created_at
                    FROM bot_actions
                    ORDER BY id DESC
                    LIMIT 4
                ) ORDER BY id ASC
                """
            ).fetchall()
            if actions:
                act_lines = "\n".join(f"- ({a['created_at']}) {a['summary']}" for a in actions)
                sections.append("[Your own recent automated actions in the server:]\n" + act_lines)

        return "\n\n".join(sections)

    def format_context_block(self, guild_id: int | None) -> str:
        return self._get_context_sync(guild_id)

    @tasks.loop(hours=DIGEST_INTERVAL_HOURS)
    async def digest_loop(self):
        await self.summarize_server_activity()

    @digest_loop.before_loop
    async def before_digest_loop(self):
        await self.bot.wait_until_ready()

    async def cog_load(self):
        self.digest_loop.start()

    def cog_unload(self):
        self.digest_loop.cancel()

    @commands.command(name="chronicle")
    async def show_chronicle(self, ctx: commands.Context):
        """Show Cortana's recent cross-channel server memory digests."""
        guild_id = ctx.guild.id if ctx.guild else None
        block = self.format_context_block(guild_id)
        if not block:
            await ctx.reply("Nothing logged in the server chronicle yet.", mention_author=False)
            return
        await ctx.reply(block[:1950], mention_author=False)


async def setup(bot):
    await bot.add_cog(ServerMemoryPlugin(bot))