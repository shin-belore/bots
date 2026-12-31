import os
import re
import json
import time
import random
import asyncio
import traceback
from pathlib import Path
from collections import defaultdict, deque

import discord
from discord.ext import commands
from dotenv import load_dotenv
from google import genai
from google.genai import types
from google.genai import errors as genai_errors
from pydantic import BaseModel

import personality

load_dotenv()


def _parse_error_log_channel_id() -> int | None:
    raw = (os.getenv("ERROR_LOG_CHANNEL_ID") or "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        print(f"[Warning] Invalid ERROR_LOG_CHANNEL_ID={raw!r}; Discord error logging disabled.", flush=True)
        return None


ERROR_LOG_CHANNEL_ID = _parse_error_log_channel_id()
MAX_RETRIES = 3
RETRY_DELAY_SECONDS = 5.0
COOLDOWN_SECONDS = 5.0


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
        self.user_cooldowns: dict[int, float] = {}

    async def setup_hook(self):
        plugins_dir = Path(__file__).parent / "plugins"
        if plugins_dir.exists():
            for file in sorted(plugins_dir.glob("*.py")):
                if file.name.startswith("_"):
                    continue
                ext_name = f"plugins.{file.stem}"
                try:
                    await self.load_extension(ext_name)
                    print(f"[Plugin Loaded] {ext_name}", flush=True)
                except Exception as e:
                    await self.log_error(f"Plugin Load ({ext_name})", e)

        guild_id_raw = os.getenv("GUILD_ID", "").strip()
        if guild_id_raw:
            guild = discord.Object(id=int(guild_id_raw))
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)

    async def log_error(self, context: str, error: Exception | str, message: discord.Message | None = None):
        tb_text = (
            "".join(traceback.format_exception(type(error), error, error.__traceback__))
            if isinstance(error, BaseException)
            else str(error)
        )
        print(f"[Error - {context}]\n{tb_text}", flush=True)

        if not ERROR_LOG_CHANNEL_ID:
            return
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
            if is_transient and attempt < MAX_RETRIES:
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
                chunk = remaining if i == bursts - 1 else remaining * random.uniform(0.35, 0.55)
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

        if not (is_dm or is_mentioned or replied_to_me):
            await self.process_commands(message)
            return

        if isinstance(message.channel, discord.Thread):
            try:
                await message.channel.join()
            except discord.HTTPException:
                pass

        now = time.time()
        if now - self.user_cooldowns.get(message.author.id, 0) < COOLDOWN_SECONDS:
            return
        self.user_cooldowns[message.author.id] = now

        clean_text = message.content
        if self.user:
            clean_text = clean_text.replace(f"<@{self.user.id}>", "").replace(f"<@!{self.user.id}>", "")
        clean_text = clean_text.strip() or "Hey!"

        channel_id = message.channel.id
        self.chat_histories[channel_id].append(
            types.Content(
                role="user",
                parts=[types.Part.from_text(text=f"[{message.author.display_name}]: {clean_text}")],
            )
        )

        try:
            reply_text, emoji = await self.generate_structured_reply(
                contents=list(self.chat_histories[channel_id]),
                system_instruction=personality.SYSTEM_PROMPT,
                temperature=0.8,
                fallback_text="My brain is on my big butt right now, try asking that again!",
            )
            reply_text = reply_text or "I was busy masturbating, try asking that again!"

            if len(reply_text) > 1990:
                reply_text = reply_text[:1987] + "..."

            self.chat_histories[channel_id].append(
                types.Content(role="model", parts=[types.Part.from_text(text=reply_text)])
            )

            await self.human_pause(
                message.channel,
                clean_text,
                reply_text,
                min_read_delay=1.5,
                max_read_delay=5.0,
                min_type_delay=1.2,
                max_type_delay=14.0,
                chars_per_second=28.0,
                allow_mid_pauses=True,
            )

            await message.reply(reply_text, mention_author=False)
            if emoji:
                try:
                    await message.add_reaction(emoji)
                except discord.HTTPException:
                    pass
        except Exception as e:
            await self.log_error("Gemini Generation", e, message=message)
            if self.chat_histories[channel_id]:
                self.chat_histories[channel_id].pop()
            try:
                await message.reply("Sorry, I'm pooping. Try again in a moment.", mention_author=False)
            except discord.HTTPException:
                pass

        await self.process_commands(message)


if __name__ == "__main__":
    bot = AgnosticBot()
    bot.run(os.environ["DISCORD_TOKEN"])