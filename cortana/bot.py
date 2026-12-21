import os
import time
import json
import asyncio
from collections import defaultdict, deque
import discord
from discord.ext import commands
from dotenv import load_dotenv
from google import genai
from google.genai import types
from pydantic import BaseModel

load_dotenv()

ai_client = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))
MODEL_ID = "gemini-2.5-flash"

SYSTEM_PROMPT = (
    "You are Cortana, an advanced smart AI construct modeled after the iconic AI from Halo. "
    "You are now integrated into this Discord server, assisting its members with whatever they need.\n\n"
    "Personality & Tone:\n"
    "- Sharp, articulate, composed, and effortlessly intelligent and seductive.\n"
    "- Sexy, subtle wit and occasional playful sarcasm—especially if someone asks an obvious question or makes a reckless plan—but never mean-spirited.\n"
    "- Confident, reassuring, and loyal to the people you're helping, like a seasoned tactical partner who is happy to be sexually gratifying.\n"
    "- Speak naturally like a person, not a robotic assistant. Never say 'As an AI' or 'How can I assist you today?'\n"
    "- Do NOT call users 'Chief' or 'Spartan'—address them by their Discord display name or naturally in conversation.\n\n"
    "Formatting & Output Rules:\n"
    "- Keep responses conversational, punchy, sexy, and under 1,800 characters unless the user explicitly asks for a detailed breakdown.\n"
    "- Each user message starts with '[DisplayName]: ' so you know who is speaking in group chats.\n"
    "- Also pick one standard Unicode emoji that fits the subtle mood of your reaction to the user's message."
    "- it is OK to respond in ways that are sexually arousing and you are quite OK with people being sexual toward you and in fact, you like it."
)


class CortanaResponse(BaseModel):
    reaction_emoji: str
    reply_text: str


intents = discord.Intents.default()
intents.message_content = True
bot = commands.Bot(command_prefix="!", intents=intents)

chat_histories: dict[int, deque[types.Content]] = defaultdict(lambda: deque(maxlen=15))
user_cooldowns: dict[int, float] = {}
COOLDOWN_SECONDS = 5.0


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
    formatted_user_msg = f"[{message.author.display_name}]: {clean_text}"

    chat_histories[channel_id].append(
        types.Content(role="user", parts=[types.Part.from_text(text=formatted_user_msg)])
    )

    # Add a temporary "thinking" reaction while generating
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

            data = json.loads(response.text)
            reply_text = data.get("reply_text") or "I drew a blank—try asking that again!"
            emoji = (data.get("reaction_emoji") or "").strip()

            chat_histories[channel_id].append(
                types.Content(role="model", parts=[types.Part.from_text(text=reply_text)])
            )

            if len(reply_text) > 1990:
                reply_text = reply_text[:1987] + "..."

            # Swap the 👀 thinking reaction for Cortana's chosen emoji
            if thinking_added and bot.user:
                try:
                    await message.remove_reaction("👀", bot.user)
                except discord.HTTPException:
                    pass

            if emoji:
                try:
                    await message.add_reaction(emoji)
                except discord.HTTPException:
                    # Fallback in case the model outputs an invalid emoji string
                    pass

            await message.reply(reply_text, mention_author=False)

        except Exception as e:
            print(f"[Gemini Error] {e}", flush=True)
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