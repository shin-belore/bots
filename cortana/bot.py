import os
import re
import json
import time
import random
import asyncio
import traceback

import ipaddress
import socket
from urllib.parse import urljoin, urlparse

from pathlib import Path
from collections import defaultdict, deque

import discord
from discord.ext import commands
from dotenv import load_dotenv
from google import genai
from google.genai import types
from google.genai import errors as genai_errors
from pydantic import BaseModel

load_dotenv()

import personality

from datetime import datetime, timezone

NON_OWNER_DAILY_LIMIT = int(os.getenv("NON_OWNER_DAILY_LIMIT", "25"))
ALLOWED_ROLE_IDS = {
    int(r.strip())
    for r in os.getenv("ALLOWED_ROLE_IDS", "").split(",")
    if r.strip().isdigit()
}

ERROR_LOG_CHANNEL_ID = int(os.getenv("ERROR_LOG_CHANNEL_ID"))
MAX_RETRIES = 3
RETRY_DELAY_SECONDS = 5.0
COOLDOWN_SECONDS = 5.0

URL_PATTERN = re.compile(r"https?://\S+", re.IGNORECASE)

class StructuredReactionResponse(BaseModel):
    reaction: str
    content: str


class AgnosticBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True
        super().__init__(command_prefix="!", intents=intents)

        self.ai_client = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))
        self.chat_histories: dict[int, deque[types.Content]] = defaultdict(lambda: deque(maxlen=15))
        self.ambient_histories: dict[int, deque[str]] = defaultdict(lambda: deque(maxlen=8))
        self.user_cooldowns: dict[int, float] = {}
        self.daily_counts: dict[tuple[int, str], int] = defaultdict(int)

    async def setup_hook(self):
        """Auto-loads all plugin modules in the ./plugins directory on startup."""
        plugins_dir = Path(__file__).parent / "plugins"
        if not plugins_dir.exists():
            return

        for file in sorted(plugins_dir.glob("*.py")):
            if file.name.startswith("_"):
                continue
            ext_name = f"plugins.{file.stem}"
            try:
                await self.load_extension(ext_name)
                print(f"[Plugin Loaded] {ext_name}", flush=True)
            except Exception as e:
                await self.log_error(f"Plugin Load ({ext_name})", e)

    async def log_error(self, context: str, error: Exception | str, message: discord.Message | None = None):
        tb_text = (
            "".join(traceback.format_exception(type(error), error, error.__traceback__))
            if isinstance(error, BaseException)
            else str(error)
        )
        print(f"[Error - {context}]\n{tb_text}", flush=True)

        channel = self.get_channel(ERROR_LOG_CHANNEL_ID)
        if channel is None:
            try:
                channel = await self.fetch_channel(ERROR_LOG_CHANNEL_ID)
            except discord.HTTPException:
                return
        if not isinstance(channel, discord.abc.Messageable):
            return

        embed = discord.Embed(
            title=f"Bot Error: {context}",
            color=discord.Color.red(),
            timestamp=discord.utils.utcnow(),
        )
        if message is not None:
            embed.add_field(name="Channel ID", value=str(message.channel.id), inline=True)
            embed.add_field(name="User ID", value=str(message.author.id), inline=True)
        trimmed_tb = tb_text[-950:] if len(tb_text) > 950 else tb_text
        embed.add_field(name="Details", value=f"```py\n{trimmed_tb}\n```", inline=False)
        try:
            await channel.send(embed=embed)
        except discord.HTTPException:
            pass

    @staticmethod
    def _is_safe_public_url(url: str) -> bool:
        try:
            parsed = urlparse(url)
        except ValueError:
            return False

        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return False

        host = parsed.hostname.strip("[]").lower()
        if host in ("localhost",) or host.endswith((".local", ".internal", ".localhost")):
            return False

        try:
            addr_info = socket.getaddrinfo(host, None)
        except socket.gaierror:
            return False

        for item in addr_info:
            ip_str = item[4][0]
            try:
                ip_obj = ipaddress.ip_address(ip_str)
            except ValueError:
                return False
            if (
                ip_obj.is_private
                or ip_obj.is_loopback
                or ip_obj.is_link_local
                or ip_obj.is_multicast
                or ip_obj.is_reserved
                or ip_obj.is_unspecified
            ):
                return False

        return True

    async def _resolve_redirects(
        self,
        url: str,
        max_hops: int = 5,
        timeout_s: float = 6.0,
    ) -> str:
        cleaned = url.strip().rstrip(">.,)")
        if not self._is_safe_public_url(cleaned):
            return cleaned

        try:
            import aiohttp
        except ImportError:
            return cleaned

        current = cleaned
        headers = {"User-Agent": "Mozilla/5.0 (compatible; CortanaBot/1.0)"}
        timeout = aiohttp.ClientTimeout(total=timeout_s)

        try:
            async with aiohttp.ClientSession(headers=headers, timeout=timeout) as session:
                for _ in range(max_hops):
                    async with session.get(current, allow_redirects=False) as resp:
                        if resp.status in (301, 302, 303, 307, 308):
                            location = resp.headers.get("Location")
                            if not location:
                                break
                            next_url = urljoin(current, location)
                            if not self._is_safe_public_url(next_url):
                                break
                            current = next_url
                            continue
                        break
        except Exception:
            return cleaned

        return current

    async def _expand_urls_for_prompt(self, text: str, max_urls: int = 3) -> str:
        matches = list(dict.fromkeys(URL_PATTERN.findall(text or "")))
        if not matches:
            return text

        replacements: list[tuple[str, str]] = []
        for raw_url in matches[:max_urls]:
            cleaned_url = raw_url.rstrip(">.,)")
            resolved_url = await self._resolve_redirects(cleaned_url, max_hops=5)
            if resolved_url and resolved_url != cleaned_url:
                replacements.append((cleaned_url, f"{cleaned_url} (resolved: {resolved_url})"))

        expanded = text
        for old, annotated in replacements:
            expanded = expanded.replace(old, annotated)
        return expanded
    
    async def generate_with_retry(
        self,
        contents: list[types.Content],
        config: types.GenerateContentConfig,
        attempt: int = 1,
    ):
        try:
            return await asyncio.to_thread(
                self.ai_client.models.generate_content,
                model=personality.MODEL_ID,
                contents=contents,
                config=config,
            )
        except genai_errors.APIError as e:
            is_transient = getattr(e, "code", None) in (429, 503) or "UNAVAILABLE" in str(e)
            if is_transient and attempt <= MAX_RETRIES:
                await asyncio.sleep(RETRY_DELAY_SECONDS)
                return await self.generate_with_retry(contents, config, attempt=attempt + 1)
            raise

    @staticmethod
    def parse_structured_response(raw_text: str | None, fallback_text: str = "") -> tuple[str, str]:
        raw = (raw_text or "").strip()
        if not raw:
            return "", ""

        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.IGNORECASE).strip()
        try:
            data = json.loads(cleaned)
            if isinstance(data, dict):
                text = (data.get("content") or data.get("reply_text") or fallback_text).strip()
                emoji = (data.get("reaction") or data.get("reaction_emoji") or "").strip()
                return text, emoji
        except json.JSONDecodeError:
            pass

        return cleaned, ""

    async def generate_structured_reply(
        self,
        contents: list[types.Content],
        system_instruction: str = personality.SYSTEM_PROMPT,
        temperature: float = 0.8,
        fallback_text: str = "",
    ) -> tuple[str, str]:
        response = await self.generate_with_retry(
            contents=contents,
            config=types.GenerateContentConfig(
                system_instruction=system_instruction,
                temperature=temperature,
                response_mime_type="application/json",
                response_schema=StructuredReactionResponse,
            ),
        )
        if not response.text:
            raise ValueError("Empty response from Gemini.")
        return self.parse_structured_response(response.text, fallback_text=fallback_text)

    async def is_reply_to_bot(self, message: discord.Message) -> bool:
        if not message.reference or not message.reference.message_id or not self.user:
            return False
        if isinstance(message.reference.resolved, discord.Message):
            return message.reference.resolved.author.id == self.user.id
        try:
            ref_msg = await message.channel.fetch_message(message.reference.message_id)
            return ref_msg.author.id == self.user.id
        except discord.HTTPException:
            return False

    @staticmethod
    def _format_ambient_line(message: discord.Message, bot_user: discord.ClientUser | None) -> str:
        text = message.content or ""
        if bot_user:
            text = text.replace(f"<@{bot_user.id}>", "").replace(f"<@!{bot_user.id}>", "")
        text = " ".join(text.split()).strip()
        if not text and message.attachments:
            text = f"[attachment: {message.attachments[0].filename}]"
        elif not text and message.embeds:
            text = "[embed]"
        if not text:
            return ""
        return f"[{message.author.display_name}]: {text[:240]}"

    @staticmethod
    def _split_reply_chunks(text: str, max_chunks: int = 2, max_len: int = 1990) -> list[str]:
        normalized = re.sub(r"\n{3,}", "\n\n", (text or "").strip())
        if not normalized:
            return []

        parts = [p.strip() for p in normalized.split("\n\n") if p.strip()]
        if len(parts) <= 1:
            chunks = [normalized]
        else:
            chunks = [parts[0]]
            rest = "\n\n".join(parts[1:]).strip()
            if rest:
                if len(chunks) + 1 <= max_chunks:
                    chunks.append(rest)
                else:
                    chunks[-1] = f"{chunks[-1]}\n\n{rest}"

        bounded: list[str] = []
        for chunk in chunks[:max_chunks]:
            if len(chunk) > max_len:
                chunk = chunk[: max_len - 3] + "..."
            bounded.append(chunk)
        return bounded

    @staticmethod
    def _contains_url(text: str) -> bool:
        return bool(URL_PATTERN.search(text or ""))

    async def generate_url_aware_reply(
        self,
        contents: list[types.Content],
        system_instruction: str = personality.SYSTEM_PROMPT,
        temperature: float = 0.7,
        fallback_text: str = "I couldn't pull a summary from that link.",
    ) -> tuple[str, str]:
        summary_hint = (
            f"{system_instruction}\n\n"
            "When URLs are present, summarize the key facts concisely in plain Discord text "
            "(short bullets or 1-2 short paragraphs, no JSON required). "
            "If a URL cannot be accessed or is behind a paywall/redirect, say so plainly."
        )
        response = await self.generate_with_retry(
            contents=contents,
            config=types.GenerateContentConfig(
                system_instruction=summary_hint,
                temperature=temperature,
                tools=[types.Tool(url_context=types.UrlContext())],
            ),
        )
        if not response.text:
            raise ValueError("Empty response from Gemini URL Context.")
        return self.parse_structured_response(response.text, fallback_text=fallback_text)

    async def on_ready(self):
        print(f"{self.user} is online (ID: {self.user.id})", flush=True)

    async def human_pause(
        self,
        channel: discord.abc.Messageable,
        prompt_text: str = "",
        reply_text: str = "",
        *,
        min_read_delay: float = 1.5,
        max_read_delay: float = 5.0,
        min_type_delay: float = 1.2,
        max_type_delay: float = 14.0,
        chars_per_second: float = 28.0,
        allow_mid_pauses: bool = True,
    ) -> None:
        read_factor = min(len(prompt_text) / 140.0, 1.0) * max(max_read_delay - min_read_delay, 0.0)
        read_delay = min(random.uniform(0.85, 1.15) * (min_read_delay + read_factor), max_read_delay)
        if read_delay > 0:
            await asyncio.sleep(read_delay)

        raw_type = len(reply_text) / max(chars_per_second, 1.0)
        base_type = min(max(raw_type, min_type_delay), max_type_delay)
        total_type_time = min(random.uniform(base_type * 0.85, base_type * 1.15), max_type_delay)

        if allow_mid_pauses and total_type_time >= 4.5 and hasattr(channel, "typing"):
            bursts = 3 if total_type_time >= 9.0 else 2
            remaining = total_type_time

            for i in range(bursts):
                if i == bursts - 1:
                    chunk = remaining
                else:
                    chunk = remaining * random.uniform(0.35, 0.55)
                    remaining -= chunk

                async with channel.typing():
                    await asyncio.sleep(chunk)

                if i < bursts - 1:
                    await asyncio.sleep(random.uniform(2.0, 4.5))
        elif hasattr(channel, "typing"):
            async with channel.typing():
                await asyncio.sleep(total_type_time)
        else:
            await asyncio.sleep(total_type_time)

    async def on_message(self, message: discord.Message):
        if message.author.bot:
            return

        is_dm = isinstance(message.channel, discord.DMChannel)
        is_mentioned = (self.user in message.mentions) if self.user else False
        replied_to_me = False if (is_dm or is_mentioned) else await self.is_reply_to_bot(message)
        channel_id = message.channel.id

        if not (is_dm or is_mentioned or replied_to_me):
            if not message.content.startswith(str(self.command_prefix)):
                line = self._format_ambient_line(message, self.user)
                if line:
                    self.ambient_histories[channel_id].append(line)
            await self.process_commands(message)
            return

        if isinstance(message.channel, discord.Thread):
            try:
                await message.channel.join()
            except discord.HTTPException:
                pass

        is_owner = (
            personality.OWNER_USER_ID is not None
            and message.author.id == personality.OWNER_USER_ID
        )

        if not is_owner:
            if ALLOWED_ROLE_IDS and isinstance(message.author, discord.Member):
                member_roles = {r.id for r in message.author.roles}
                if not (member_roles & ALLOWED_ROLE_IDS):
                    return

            day_key = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            count_key = (message.author.id, day_key)
            if self.daily_counts[count_key] >= NON_OWNER_DAILY_LIMIT:
                return
            self.daily_counts[count_key] += 1

            now = time.time()
            if now - self.user_cooldowns.get(message.author.id, 0) < COOLDOWN_SECONDS:
                return
            self.user_cooldowns[message.author.id] = now

        clean_text = message.content
        if self.user:
            clean_text = (
                clean_text.replace(f"<@{self.user.id}>", "")
                .replace(f"<@!{self.user.id}>", "")
            )
        clean_text = clean_text.strip() or "Hey!"

        # Keep raw URLs in clean_text for Discord/logging; expand safely for Gemini's prompt.
        prompt_text = await self._expand_urls_for_prompt(clean_text, max_urls=3)
        has_url = self._contains_url(prompt_text)

        ambient_lines = list(self.ambient_histories[channel_id])
        self.ambient_histories[channel_id].clear()
        ambient_block = (
            f"[Recent overheard channel messages before you were addressed:]\n"
            + "\n".join(ambient_lines[-8:])
            if ambient_lines
            else ""
        )

        voice_chat = self.get_cog("VoiceChatPlugin")
        if voice_chat:
            print(f"[Plugin Loaded] {voice_chat}", flush=True)

        mem_cog = self.get_cog("UserMemoryPlugin")
        mem_block = mem_cog.format_context_block(message.author) if mem_cog else ""

        briefing_cog = self.get_cog("WorldBriefingPlugin")
        briefing_block = briefing_cog.format_context_block() if briefing_cog else ""

        now_local = datetime.now().astimezone().strftime("%A, %b %d, %Y at %I:%M %p %Z")
        where = "Direct Message" if is_dm else f"#{message.channel.name}"
        identity_note = (
            "Speaker is the Server Owner (shin'belore)."
            if is_owner
            else f"Speaker is server member {message.author.display_name}."
        )
        state_block = f"[Live context: {now_local} | Location: {where} | {identity_note}]"

        server_mem = self.get_cog("ServerMemoryPlugin")
        if server_mem:
            await server_mem.hydrate_channel_history(channel_id)

        guild_id = message.guild.id if message.guild else None
        server_block = server_mem.format_context_block(guild_id) if server_mem else ""
        profile_block = server_mem.format_user_profile(message.author.id) if server_mem else ""

        prefix_parts = [
            p for p in (state_block, server_block, briefing_block, ambient_block, mem_block, profile_block) if p
        ]

        if prefix_parts:
            turn_text = (
                "\n\n".join(prefix_parts)
                + f"\n\n[{message.author.display_name}]: {prompt_text}"
            )
        else:
            turn_text = f"[{message.author.display_name}]: {prompt_text}"

        self.chat_histories[channel_id].append(
            types.Content(role="user", parts=[types.Part.from_text(text=turn_text)])
        )

        try:
            if has_url:
                reply_text, emoji = await self.generate_url_aware_reply(
                    contents=list(self.chat_histories[channel_id]),
                    system_instruction=personality.SYSTEM_PROMPT,
                    temperature=0.7,
                    fallback_text="I couldn't pull a summary from that link.",
                )
            else:
                reply_text, emoji = await self.generate_structured_reply(
                    contents=list(self.chat_histories[channel_id]),
                    system_instruction=personality.SYSTEM_PROMPT,
                    temperature=0.8,
                    fallback_text="I drew a blank—try asking that again!",
                )
            reply_text = reply_text or "I drew a blank—try asking that again!"

            if server_mem:
                await server_mem.save_turn(channel_id, "user", f"[{message.author.display_name}]: {prompt_text}")
                await server_mem.save_turn(channel_id, "model", reply_text)
                await server_mem.capture_preferences_from_message(message.author.id, clean_text)

            self.chat_histories[channel_id].append(
                types.Content(role="model", parts=[types.Part.from_text(text=reply_text)])
            )

            chunks = self._split_reply_chunks(reply_text, max_chunks=2, max_len=1990)
            first_chunk = chunks[0] if chunks else reply_text[:1990]
            second_chunk = chunks[1] if len(chunks) > 1 else ""

            await self.human_pause(
                message.channel,
                clean_text,
                first_chunk,
                min_read_delay=1.5,
                max_read_delay=5.0,
                min_type_delay=1.2,
                max_type_delay=14.0,
                chars_per_second=28.0,
                allow_mid_pauses=True,
            )

            sent = await message.reply(first_chunk, mention_author=False)
            if emoji:
                try:
                    await message.add_reaction(emoji)
                except discord.HTTPException:
                    pass

            if second_chunk:
                if hasattr(message.channel, "typing"):
                    async with message.channel.typing():
                        await asyncio.sleep(random.uniform(1.0, 2.0))
                else:
                    await asyncio.sleep(random.uniform(1.0, 2.0))
                await message.channel.send(
                    second_chunk,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
        except Exception as e:
            await self.log_error("Gemini Generation", e, message=message)
            if self.chat_histories[channel_id]:
                self.chat_histories[channel_id].pop()
            await message.reply("My neural net hit a temporary snag. Try again in a moment.")

        await self.process_commands(message)


if __name__ == "__main__":
    bot = AgnosticBot()
    bot.run(os.getenv("DISCORD_TOKEN"))