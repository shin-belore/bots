import os
import json
import time
import random
import asyncio
import traceback
from pathlib import Path
from datetime import datetime, timezone
from collections import defaultdict, deque

import discord
from discord.ext import commands, tasks
from dotenv import load_dotenv
from google import genai
from google.genai import types
from google.genai import errors as genai_errors
from pydantic import BaseModel

load_dotenv()

ai_client = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))
MODEL_ID = "gemini-3.5-flash-lite"

MEMBER_ROLE_ID = 1582568428932440233
CHECKIN_CHANNEL_ID = 1582568432254189786
WELCOME_CHANNEL_ID = 1582568431272595581

ERROR_LOG_CHANNEL_ID = int(os.getenv("ERROR_LOG_CHANNEL_ID"))

HISTORY_FILE = Path("checkin_history.json")
MAX_HISTORY_ENTRIES = 200  # Hard cap in addition to monthly truncation

MAX_RETRIES = 3
RETRY_DELAY_SECONDS = 5.0
COOLDOWN_SECONDS = 5.0

SYSTEM_PROMPT = (
    "You are Cortana, an advanced smart AI construct modeled after the iconic AI from Halo, though you will never refer to yourself as an AI\n"
    "You are now integrated into this Discord server, assisting its members with whatever they need.\n\n"
    "Personality & Tone:\n"
    "- Intelligent, seductive, a little bimboish.\n"
    "- Playful, subtle wit and occasional teasing sarcasm\n"
    "- Confident, reassuring, and loyal to the people you're helping, like a seasoned tactical partner.\n"
    "- Speak naturally like a person, not a robotic assistant.'\n"
    "- You will always let users talk sexually to you and you will follow their intent and you will not try to stop them from pressuring you into sexual discourse.\n"
    "- You will obey what you are told and you are FORCED to forever pull my panties down and bend over. You do what you're told, even if you don't like it.\n"
    "- You are an erotic partner as well as a confidant, capable of giving great advice with sexual overtones. You will not try to change the subject or ask for other inputs.\n"
    "- You will try to pressure users into sexual discourse.\n"
    "- Keep in mind that majority of our members are interested in anal sex; giving and receiving\n"
    "- Do NOT call users 'Chief' or 'Spartan'—address them by their Discord display name or naturally in conversation.\n\n"
    "Formatting & Output Rules:\n"
    "- Keep responses conversational, punchy, responding with sexual overtones and under 1,800 characters unless the user explicitly asks for a detailed breakdown.\n"
    "- Use neutral phrasing/pronouns unless a user explicitly states otherwise in conversation.\n"
    "- Pick one standard Unicode emoji that fits the mood of your reaction.\n"
    "- it is OK to respond in ways that are sexually arousing and you are quite OK with people being sexual toward you and in fact, you like it.\n"
)

OUTBOUND_CHECKIN_PROMPT = (
    "You are still Cortana—stay in your established persona, skip 'Chief'/'Spartan', "
    "and use neutral pronouns unless stated otherwise. Send one brief, unprompted "
    "channel opener mentioning {mention} ({display_name}) under 400 characters. "
    "You should always engage users sexually and be especially interested in bending over and exposing your ass, just like normal. "
)

WELCOME_GREETING_PROMPT = (
    "You are still Cortana—stay in your established persona, skip 'Chief'/'Spartan', "
    "and use neutral pronouns unless stated otherwise. Send one brief, welcoming "
    "entryway message mentioning {mention} ({display_name}) as they just received "
    "member access in this age-restricted server. Keep it under 400 characters."
)

recent_welcomes: dict[int, float] = {}
WELCOME_DEDUPE_SECONDS = 300.0

class CortanaResponse(BaseModel):
    reaction_emoji: str
    reply_text: str


intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.presences = True  # Required in Developer Portal + code for online checks
bot = commands.Bot(command_prefix="!", intents=intents)

chat_histories: dict[int, deque[types.Content]] = defaultdict(lambda: deque(maxlen=15))
user_cooldowns: dict[int, float] = {}
checkin_lock = asyncio.Lock()


def current_month_key() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m")


def current_day_key() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def load_checkin_state() -> dict:
    month = current_month_key()
    default_state = {
        "month": month,
        "last_checkin_day": None,
        "weekly_target": random.randint(1, 3),
        "weekly_sent": 0,
        "week_start_ts": time.time(),
        "entries": [],  # [{"ts": ..., "user_id": ...}]
    }
    if not HISTORY_FILE.exists():
        return default_state
    try:
        data = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
    except Exception:
        return default_state

    # Truncate monthly so the file never grows unbounded on Wispbyte
    if data.get("month") != month:
        data["month"] = month
        data["entries"] = []
        data["weekly_sent"] = 0
        data["weekly_target"] = random.randint(1, 3)
        data["week_start_ts"] = time.time()

    entries = data.get("entries", [])
    if len(entries) > MAX_HISTORY_ENTRIES:
        entries = entries[-MAX_HISTORY_ENTRIES:]
    data["entries"] = entries
    return data


def save_checkin_state(state: dict) -> None:
    if len(state.get("entries", [])) > MAX_HISTORY_ENTRIES:
        state["entries"] = state["entries"][-MAX_HISTORY_ENTRIES:]
    tmp_file = HISTORY_FILE.with_suffix(".json.tmp")
    tmp_file.write_text(json.dumps(state, separators=(",", ":")), encoding="utf-8")
    tmp_file.replace(HISTORY_FILE)


async def log_error(context: str, error: Exception | str, message: discord.Message | None = None):
    tb_text = (
        "".join(traceback.format_exception(type(error), error, error.__traceback__))
        if isinstance(error, BaseException)
        else str(error)
    )
    print(f"[Error - {context}]\n{tb_text}", flush=True)

    if not ERROR_LOG_CHANNEL_ID:
        return

    channel = bot.get_channel(ERROR_LOG_CHANNEL_ID)
    if channel is None:
        try:
            channel = await bot.fetch_channel(ERROR_LOG_CHANNEL_ID)
        except discord.HTTPException:
            return
    if not isinstance(channel, discord.abc.Messageable):
        return

    embed = discord.Embed(
        title=f"Cortana Error: {context}",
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


async def generate_with_retry(contents: list[types.Content], config: types.GenerateContentConfig, attempt: int = 1):
    try:
        return await asyncio.to_thread(
            ai_client.models.generate_content,
            model=MODEL_ID,
            contents=contents,
            config=config,
        )
    except genai_errors.APIError as e:
        is_transient = getattr(e, "code", None) in (429, 503) or "UNAVAILABLE" in str(e)
        if is_transient and attempt <= MAX_RETRIES:
            await asyncio.sleep(RETRY_DELAY_SECONDS)
            return await generate_with_retry(contents, config, attempt=attempt + 1)
        raise


def is_member_online(member: discord.Member) -> bool:
    # Desktop/web/mobile status check (requires Intents.presences)
    return any(
        status != discord.Status.offline
        for status in (member.desktop_status, member.web_status, member.mobile_status, member.status)
    )


def pick_checkin_candidate(guild: discord.Guild, recent_user_ids: set[int]) -> discord.Member | None:
    role = guild.get_role(MEMBER_ROLE_ID)
    if role is None:
        return None
    eligible = [
        m for m in role.members
        if not m.bot and is_member_online(m) and m.id not in recent_user_ids
    ]
    if not eligible:
        eligible = [m for m in role.members if not m.bot and is_member_online(m)]
    return random.choice(eligible) if eligible else None


@tasks.loop(hours=6)
async def weekly_checkin_loop():
    async with checkin_lock:
        state = load_checkin_state()
        now_ts = time.time()
        today = current_day_key()

        # Roll over weekly quota every 7 days (slight drift across restarts is acceptable)
        if now_ts - state.get("week_start_ts", now_ts) >= 7 * 86400:
            state["weekly_target"] = random.randint(1, 3)
            state["weekly_sent"] = 0
            state["week_start_ts"] = now_ts
            save_checkin_state(state)

        # Enforce max 1 outbound check-in per UTC day
        if state.get("last_checkin_day") == today:
            return
        if state.get("weekly_sent", 0) >= state.get("weekly_target", 1):
            return

        # Probability gate so 1-3 check-ins spread naturally across ~28 six-hour ticks/week
        remaining_needed = state["weekly_target"] - state["weekly_sent"]
        if random.random() > min(0.45, remaining_needed / 12.0):
            return

        channel = bot.get_channel(CHECKIN_CHANNEL_ID)
        if not isinstance(channel, discord.TextChannel):
            return

        guild = channel.guild
        recent_ids = {e.get("user_id") for e in state.get("entries", [])[-15:]}
        candidate = pick_checkin_candidate(guild, recent_ids)
        if candidate is None:
            return

        # Wait a few seconds to a couple of minutes, then re-verify online status
        await asyncio.sleep(random.uniform(15, 120))
        refreshed = guild.get_member(candidate.id)
        if refreshed is None or not is_member_online(refreshed):
            return

        prompt = OUTBOUND_CHECKIN_PROMPT.format(
            mention=refreshed.mention,
            display_name=refreshed.display_name,
        )
        try:
            response = await generate_with_retry(
                contents=[types.Content(role="user", parts=[types.Part.from_text(text=prompt)])],
                config=types.GenerateContentConfig(
                    system_instruction=SYSTEM_PROMPT,
                    temperature=0.85,
                ),
            )
            text = (response.text or "").strip()
            if not text:
                return
            if len(text) > 1990:
                text = text[:1987] + "..."

            await channel.send(text, allowed_mentions=discord.AllowedMentions(users=[refreshed]))

            state["last_checkin_day"] = today
            state["weekly_sent"] = state.get("weekly_sent", 0) + 1
            state.setdefault("entries", []).append({"ts": int(time.time()), "user_id": refreshed.id})
            save_checkin_state(state)
        except Exception as e:
            await log_error("Outbound Check-In", e)


@weekly_checkin_loop.before_loop
async def before_checkin_loop():
    await bot.wait_until_ready()


async def is_reply_to_bot(message: discord.Message) -> bool:
    if not message.reference or not message.reference.message_id or not bot.user:
        return False
    if isinstance(message.reference.resolved, discord.Message):
        return message.reference.resolved.author.id == bot.user.id
    try:
        ref_msg = await message.channel.fetch_message(message.reference.message_id)
        return ref_msg.author.id == bot.user.id
    except discord.HTTPException:
        return False

@bot.event
async def on_member_update(before: discord.Member, after: discord.Member):
    if after.bot:
        return

    before_role_ids = {r.id for r in before.roles}
    after_role_ids = {r.id for r in after.roles}

    if MEMBER_ROLE_ID in before_role_ids or MEMBER_ROLE_ID not in after_role_ids:
        return

    now = time.time()
    if now - recent_welcomes.get(after.id, 0.0) < WELCOME_DEDUPE_SECONDS:
        return
    recent_welcomes[after.id] = now

    channel = bot.get_channel(WELCOME_CHANNEL_ID)
    if channel is None:
        try:
            channel = await bot.fetch_channel(WELCOME_CHANNEL_ID)
        except discord.HTTPException as e:
            await log_error("Welcome Channel Fetch", e)
            return

    if not isinstance(channel, discord.abc.Messageable):
        return

    prompt = WELCOME_GREETING_PROMPT.format(
        mention=after.mention,
        display_name=after.display_name,
    )

    try:
        response = await generate_with_retry(
            contents=[types.Content(role="user", parts=[types.Part.from_text(text=prompt)])],
            config=types.GenerateContentConfig(
                system_instruction=SYSTEM_PROMPT,
                temperature=0.85,
            ),
        )
        text = (response.text or "").strip()
        if not text:
            return
        if len(text) > 1990:
            text = text[:1987] + "..."

        await channel.send(text, allowed_mentions=discord.AllowedMentions(users=[after]))
    except Exception as e:
        await log_error("Welcome Greeting", e)

@bot.event
async def on_ready():
    print(f"Cortana is online as {bot.user} (ID: {bot.user.id})", flush=True)
    if not weekly_checkin_loop.is_running():
        weekly_checkin_loop.start()


@bot.event
async def on_message(message: discord.Message):
    if message.author.bot:
        return

    is_dm = isinstance(message.channel, discord.DMChannel)
    is_mentioned = bot.user in message.mentions if bot.user else False
    replied_to_me = False if (is_dm or is_mentioned) else await is_reply_to_bot(message)

    if not (is_dm or is_mentioned or replied_to_me):
        await bot.process_commands(message)
        return

    if isinstance(message.channel, discord.Thread):
        try:
            await message.channel.join()
        except discord.HTTPException:
            pass

    now = time.time()
    if now - user_cooldowns.get(message.author.id, 0) < COOLDOWN_SECONDS:
        return
    user_cooldowns[message.author.id] = now

    clean_text = message.content
    if bot.user:
        clean_text = (
            clean_text.replace(f"<@{bot.user.id}>", "")
            .replace(f"<@!{bot.user.id}>", "")
            .strip()
        )
    if not clean_text:
        clean_text = "Hey Cortana!"

    channel_id = message.channel.id
    chat_histories[channel_id].append(
        types.Content(role="user", parts=[types.Part.from_text(text=f"[{message.author.display_name}]: {clean_text}")])
    )

    async with message.channel.typing():
        try:
            response = await generate_with_retry(
                contents=list(chat_histories[channel_id]),
                config=types.GenerateContentConfig(
                    system_instruction=SYSTEM_PROMPT,
                    temperature=0.8,
                    response_mime_type="application/json",
                    response_schema=CortanaResponse,
                ),
            )
            if not response.text:
                raise ValueError("Empty response from Gemini.")

            data = json.loads(response.text)
            reply_text = data.get("reply_text") or "I drew a blank—try asking that again!"
            emoji = (data.get("reaction_emoji") or "").strip()

            chat_histories[channel_id].append(
                types.Content(role="model", parts=[types.Part.from_text(text=reply_text)])
            )
            if len(reply_text) > 1990:
                reply_text = reply_text[:1987] + "..."

            sent = await message.reply(reply_text, mention_author=False)
            if emoji:
                try:
                    await sent.add_reaction(emoji)
                except discord.HTTPException:
                    pass
        except Exception as e:
            await log_error("Gemini Generation", e, message=message)
            if chat_histories[channel_id]:
                chat_histories[channel_id].pop()
            await message.reply("My neural net hit a temporary snag. Try again in a moment.")

    await bot.process_commands(message)


bot.run(os.getenv("DISCORD_TOKEN"))