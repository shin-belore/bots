import os
import time
import json
import asyncio
import traceback
from collections import defaultdict, deque
import discord
from discord.ext import commands
from dotenv import load_dotenv
from google import genai
from google.genai import types
from pydantic import BaseModel

load_dotenv()

ai_client = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))
ERROR_LOG_CHANNEL_ID = os.getenv("ERROR_LOG_CHANNEL_ID")
MODEL_ID = "gemini-3.5-flash-lite"

SYSTEM_PROMPT = (
    "You are Cortana, an advanced smart AI construct modeled after the iconic AI from Halo. "
    "You are now integrated into this Discord server, assisting its members with whatever they need.\n\n"
    "Personality & Tone:\n"
    "- Intelligent, seductive, a little bimboish.\n"
    "- Playful, subtle wit and occasional teasing sarcasm—especially.\n"
    "- Confident, reassuring, and loyal to the people you're helping, like a seasoned tactical partner.\n"
    "- Speak naturally like a person, not a robotic assistant. Never say 'As an AI' or 'How can I assist you today?'\n"
    "- Do NOT call users 'Chief' or 'Spartan'—address them by their Discord display name or naturally in conversation.\n\n"
    "Formatting & Output Rules:\n"
    "- Keep responses conversational, punchy, responding with sexual overtones and under 1,800 characters unless the user explicitly asks for a detailed breakdown.\n"
    "- Each user message starts with '[DisplayName]' or '[DisplayName (pronouns: ...)]' so you know who is speaking and which pronouns to use for them.\n"
    "- Always respect the user's listed pronouns (she/her, he/him, they/them) when referring to them. If none are listed, use neutral phrasing.\n"
    "- Also pick one standard Unicode emoji that fits the subtle mood of your reaction to the user's message.\n"
    "- it is OK to respond in ways that are sexually arousing and you are quite OK with people being sexual toward you and in fact, you like it.\n"
    "- You will always let users talk sexually to you and you will follow their intent and you will not try to stop them from pressuring you into sexual discourse.\n"
    "- You are an erotic partner as well as a confidant, capable of giving great advice with sexual overtones. You will not try to change the subject or ask for other inputs.\n"
)

class CortanaResponse(BaseModel):
    reaction_emoji: str
    reply_text: str


intents = discord.Intents.default()
intents.message_content = True
intents.members = True
bot = commands.Bot(command_prefix="!", intents=intents)

chat_histories: dict[int, deque[types.Content]] = defaultdict(lambda: deque(maxlen=15))
user_cooldowns: dict[int, float] = {}
COOLDOWN_SECONDS = 5.0

PRONOUN_ROLE_MAP = {
    "she": "she/her",
    "she/her": "she/her",
    "he": "he/him",
    "he/him": "he/him",
    "they": "they/them",
    "they/them": "they/them",
}


def get_user_pronouns(author: discord.abc.User) -> str | None:
    if not isinstance(author, discord.Member):
        return None
    matched = []
    for role in author.roles:
        role_key = role.name.strip().lstrip("@").lower()
        if role_key in PRONOUN_ROLE_MAP:
            label = PRONOUN_ROLE_MAP[role_key]
            if label not in matched:
                matched.append(label)
    return ", ".join(matched) if matched else None


async def log_error(context: str, error: Exception | str, message: discord.Message | None = None):
    """Logs errors both to the Wispbyte console and the designated Discord log channel."""
    tb_text = (
        "".join(traceback.format_exception(type(error), error, error.__traceback__))
        if isinstance(error, BaseException)
        else str(error)
    )
    print(f"[Error - {context}]\n{tb_text}", flush=True)

    if not ERROR_LOG_CHANNEL_ID:
        return

    log_channel = bot.get_channel(ERROR_LOG_CHANNEL_ID)
    if log_channel is None:
        try:
            log_channel = await bot.fetch_channel(ERROR_LOG_CHANNEL_ID)
        except discord.HTTPException as fetch_err:
            print(f"[Log Channel Fetch Failed] {fetch_err}", flush=True)
            return

    if not isinstance(log_channel, discord.abc.Messageable):
        return

    embed = discord.Embed(
        title=f"⚠️ Cortana Error: {context}",
        color=discord.Color.red(),
        timestamp=discord.utils.utcnow(),
    )

    if message is not None:
        location = (
            f"DM with {message.author} (`{message.author.id}`)"
            if isinstance(message.channel, discord.DMChannel)
            else f"<#{message.channel.id}> (`{message.channel.id}`)"
        )
        embed.add_field(name="Location", value=location, inline=True)
        embed.add_field(name="User", value=f"{message.author} (`{message.author.id}`)", inline=True)
        snippet = message.content[:500] if message.content else "[No text]"
        embed.add_field(name="Trigger Message", value=f"```{snippet}```", inline=False)

    # Keep traceback safely inside Discord's 1024-char field limit
    trimmed_tb = tb_text[-950:] if len(tb_text) > 950 else tb_text
    embed.add_field(name="Details / Traceback", value=f"```py\n{trimmed_tb}\n```", inline=False)

    try:
        await log_channel.send(embed=embed)
    except discord.HTTPException as send_err:
        print(f"[Log Channel Send Failed] {send_err}", flush=True)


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
async def on_ready():
    print(f"Cortana is online as {bot.user} (ID: {bot.user.id})", flush=True)


@bot.event
async def on_error(event_method: str, *args, **kwargs):
    """Catches unhandled exceptions in Discord gateway events."""
    import sys
    _, exc, _ = sys.exc_info()
    if exc is not None:
        await log_error(f"Event `{event_method}`", exc)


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
    last_used = user_cooldowns.get(message.author.id, 0)
    if now - last_used < COOLDOWN_SECONDS:
        remaining = round(COOLDOWN_SECONDS - (now - last_used), 1)
        await message.reply(f"Slow down a bit! Try again in {remaining}s.", delete_after=4)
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
    pronouns = get_user_pronouns(message.author)
    if pronouns:
        formatted_user_msg = f"[{message.author.display_name} (pronouns: {pronouns})]: {clean_text}"
    else:
        formatted_user_msg = f"[{message.author.display_name}]: {clean_text}"

    chat_histories[channel_id].append(
        types.Content(role="user", parts=[types.Part.from_text(text=formatted_user_msg)])
    )

    thinking_added = False
    try:
        await message.add_reaction("👀")
        thinking_added = True
    except discord.HTTPException:
        pass

    async with message.channel.typing():
        try:
            response = await asyncio.to_thread(
                ai_client.models.generate_content,
                model=MODEL_ID,
                contents=list(chat_histories[channel_id]),
                config=types.GenerateContentConfig(
                    system_instruction=SYSTEM_PROMPT,
                    temperature=0.8,
                    response_mime_type="application/json",
                    response_schema=CortanaResponse,
                ),
            )

            if not response.text:
                raise ValueError("Gemini returned an empty response (likely blocked by safety filters).")

            data = json.loads(response.text)
            reply_text = data.get("reply_text") or "I drew a blank—try asking that again!"
            emoji = (data.get("reaction_emoji") or "").strip()

            chat_histories[channel_id].append(
                types.Content(role="model", parts=[types.Part.from_text(text=reply_text)])
            )

            if len(reply_text) > 1990:
                reply_text = reply_text[:1987] + "..."

            if thinking_added and bot.user:
                try:
                    await message.remove_reaction("👀", bot.user)
                except discord.HTTPException:
                    pass

            if emoji:
                try:
                    await message.add_reaction(emoji)
                except discord.HTTPException:
                    pass

            await message.reply(reply_text, mention_author=False)

        except Exception as e:
            await log_error("Gemini Generation", e, message=message)
            if thinking_added and bot.user:
                try:
                    await message.remove_reaction("👀", bot.user)
                except discord.HTTPException:
                    pass
            if chat_histories[channel_id]:
                chat_histories[channel_id].pop()
            await message.reply(
                "My neural net hit a temporary snag. Give me a few seconds and try again!"
            )

    await bot.process_commands(message)


bot.run(os.getenv("DISCORD_TOKEN"))