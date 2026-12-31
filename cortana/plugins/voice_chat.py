import asyncio
import io
import os
import tempfile
import wave
from pathlib import Path

import aiohttp
import discord
import edge_tts
from discord.ext import commands
from discord.ext import voice_recv
from google.genai import types

VOICE_NAME = os.getenv("CORTANA_TTS_VOICE", "en-US-JennyNeural")
VOICE_RATE = os.getenv("CORTANA_TTS_RATE", "+0%")
VOICE_PITCH = os.getenv("CORTANA_TTS_PITCH", "-2Hz")
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()


class VoiceChatPlugin(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self._busy_guilds: set[int] = set()

    @commands.command(name="join")
    async def join_voice(self, ctx: commands.Context):
        """Join the caller's voice channel and start listening."""
        if not ctx.author.voice or not ctx.author.voice.channel:
            await ctx.reply("Join a voice channel first, then run `!join`.", mention_author=False)
            return

        channel = ctx.author.voice.channel
        if ctx.guild.voice_client:
            await ctx.guild.voice_client.move_to(channel)
            vc = ctx.guild.voice_client
        else:
            vc = await channel.connect(cls=voice_recv.VoiceRecvClient)

        sink = voice_recv.WaveSink(self._on_audio_chunk)
        vc.listen(sink)
        await ctx.reply(f"Connected to **{channel.name}**—speak when ready.", mention_author=False)

    @commands.command(name="leave")
    async def leave_voice(self, ctx: commands.Context):
        """Disconnect from voice."""
        if ctx.guild.voice_client:
            await ctx.guild.voice_client.disconnect(force=True)
            await ctx.reply("Disconnected from voice.", mention_author=False)

    def _on_audio_chunk(self, user: discord.User | discord.Member | None, data):
        if not user or user.bot:
            return
        guild = getattr(user, "guild", None)
        if not guild or guild.id in self._busy_guilds:
            return
        wav_bytes = getattr(data, "wav_bytes", None)
        if not wav_bytes or len(wav_bytes) < 8000:
            return
        self._busy_guilds.add(guild.id)
        asyncio.run_coroutine_threadsafe(
            self._handle_utterance(guild, user, wav_bytes),
            self.bot.loop,
        )

    async def _transcribe_wav(self, wav_bytes: bytes) -> str:
        if GROQ_API_KEY:
            form = aiohttp.FormData()
            form.add_field("file", wav_bytes, filename="clip.wav", content_type="audio/wav")
            form.add_field("model", "whisper-large-v3-turbo")
            headers = {"Authorization": f"Bearer {GROQ_API_KEY}"}
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    "https://api.groq.com/openai/v1/audio/transcriptions",
                    data=form,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=20),
                ) as resp:
                    if resp.status == 200:
                        payload = await resp.json()
                        return (payload.get("text") or "").strip()

        # Fallback: Gemini audio understanding using the bot's existing client
        resp = await self.bot.generate_with_retry(
            contents=[
                types.Content(
                    role="user",
                    parts=[
                        types.Part.from_bytes(data=wav_bytes, mime_type="audio/wav"),
                        types.Part.from_text(text="Transcribe this speech accurately. Return only the words spoken."),
                    ],
                )
            ],
            config=types.GenerateContentConfig(temperature=0.0),
        )
        return (resp.text or "").strip()

    async def _speak_reply(self, vc: voice_recv.VoiceRecvClient, text: str) -> None:
        if not vc or not vc.is_connected():
            return
        with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as tmp:
            mp3_path = Path(tmp.name)
        try:
            communicate = edge_tts.Communicate(
                text[:600],
                voice=VOICE_NAME,
                rate=VOICE_RATE,
                pitch=VOICE_PITCH,
            )
            await communicate.save(str(mp3_path))
            source = discord.FFmpegPCMAudio(str(mp3_path))
            done = asyncio.Event()

            def _after(err):
                if err:
                    asyncio.run_coroutine_threadsafe(
                        self.bot.log_error("Voice TTS Playback", err),
                        self.bot.loop,
                    )
                self.bot.loop.call_soon_threadsafe(done.set)

            if vc.is_playing():
                vc.stop()
            vc.play(source, after=_after)
            await done.wait()
        finally:
            mp3_path.unlink(missing_ok=True)

    async def _handle_utterance(self, guild: discord.Guild, user: discord.Member, wav_bytes: bytes):
        try:
            transcript = await self._transcribe_wav(wav_bytes)
            if not transcript or len(transcript) < 2:
                return

            server_mem = self.bot.get_cog("ServerMemoryPlugin")
            briefing_cog = self.bot.get_cog("WorldBriefingPlugin")
            parts = []
            if server_mem:
                profile = server_mem.format_user_profile(user.id)
                chronicle = server_mem.format_context_block(guild.id)
                if profile:
                    parts.append(profile)
                if chronicle:
                    parts.append(chronicle)
            if briefing_cog:
                briefing = briefing_cog.format_context_block()
                if briefing:
                    parts.append(briefing)

            context_prefix = "\n\n".join(parts)
            prompt = (
                f"{context_prefix}\n\n[Voice speaker {user.display_name}]: {transcript}"
                if context_prefix
                else f"[Voice speaker {user.display_name}]: {transcript}"
            )

            resp = await self.bot.generate_with_retry(
                contents=[types.Content(role="user", parts=[types.Part.from_text(text=prompt)])],
                config=types.GenerateContentConfig(
                    system_instruction=getattr(self.bot, "personality_prompt", None)
                    or __import__("personality").SYSTEM_PROMPT,
                    temperature=0.75,
                ),
            )
            reply = (resp.text or "").strip()
            if not reply:
                return

            if server_mem and guild.voice_client:
                vc_channel_id = guild.voice_client.channel.id
                await server_mem.save_turn(vc_channel_id, "user", f"[Voice {user.display_name}]: {transcript}")
                await server_mem.save_turn(vc_channel_id, "model", reply)

            vc = guild.voice_client
            if isinstance(vc, voice_recv.VoiceRecvClient):
                await self._speak_reply(vc, reply)
        except Exception as e:
            await self.bot.log_error("Voice Chat Pipeline", e)
        finally:
            self._busy_guilds.discard(guild.id)


async def setup(bot):
    await bot.add_cog(VoiceChatPlugin(bot))