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

class BufferedVoiceSink(voice_recv.AudioSink):
    def __init__(self, cog: "VoiceChatPlugin", silence_sec: float = 1.0, max_sec: float = 12.0):
        self.cog = cog
        self.silence_sec = silence_sec
        self.max_bytes = int(48000 * 2 * 2 * max_sec)
        self._buffers: dict[int, bytearray] = {}
        self._last_seen: dict[int, float] = {}
        self._users: dict[int, discord.User | discord.Member] = {}
        self._guild_id: int | None = None
        self._flusher_task: asyncio.Task | None = None
        super().__init__()

    def cleanup(self) -> None:
        task = getattr(self, "_flusher_task", None)
        if task and not task.done():
            self.cog.bot.loop.call_soon_threadsafe(task.cancel)
        self._buffers.clear()
        self._last_seen.clear()
        self._users.clear()

    def attach_guild(self, guild_id: int) -> None:
        self._guild_id = guild_id
        if self._flusher_task is None or self._flusher_task.done():
            self._flusher_task = asyncio.run_coroutine_threadsafe(
                self._flush_loop(),
                self.cog.bot.loop,
            ).result() if False else None
            self._flusher_task = self.cog.bot.loop.create_task(self._flush_loop())

    def wants_opus(self) -> bool:
        return False  # receive decoded PCM from voice_recv

    def write(self, user, data: voice_recv.VoiceData) -> None:
        if not user or getattr(user, "bot", False):
            return
        pcm = getattr(data, "pcm", None)
        if not pcm:
            return
        uid = user.id
        now = asyncio.get_event_loop().time() if False else __import__("time").monotonic()
        buf = self._buffers.setdefault(uid, bytearray())
        buf.extend(pcm)
        self._last_seen[uid] = now
        self._users[uid] = user

        if len(buf) >= self.max_bytes:
            self._emit_user_wav(uid)

    def _emit_user_wav(self, uid: int) -> None:
        buf = self._buffers.pop(uid, None)
        self._last_seen.pop(uid, None)
        user = self._users.pop(uid, None)
        if not buf or not user or len(buf) < 16000:
            return
        guild = self.cog.bot.get_guild(self._guild_id) if self._guild_id else getattr(user, "guild", None)
        if not guild:
            return

        wav_io = io.BytesIO()
        with wave.open(wav_io, "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(48000)
            wf.writeframes(bytes(buf))
        wav_bytes = wav_io.getvalue()
        self.cog.dispatch_utterance(guild, user, wav_bytes)

    async def _flush_loop(self) -> None:
        time_mod = __import__("time")
        try:
            while True:
                await asyncio.sleep(0.25)
                now = time_mod.monotonic()
                due = [
                    uid for uid, last in list(self._last_seen.items())
                    if (now - last) >= self.silence_sec
                ]
                for uid in due:
                    self._emit_user_wav(uid)
        except asyncio.CancelledError:
            pass

    def cleanup(self) -> None:
        if self._flusher_task and not self._flusher_task.done():
            self.cog.bot.loop.call_soon_threadsafe(self._flusher_task.cancel)
        self._buffers.clear()
        self._last_seen.clear()
        self._users.clear()

class VoiceChatPlugin(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self._busy_guilds: set[int] = set()

    @commands.command(name="say")
    async def say_text(self, ctx: commands.Context, *, text: str):
        vc = ctx.guild.voice_client if ctx.guild else None
        if not vc or not vc.is_connected():
            await ctx.reply("Join a voice channel with `!join` first.", mention_author=False)
            return
        await self._speak_reply(vc, text, fallback_channel=ctx.channel)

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
            vc = await channel.connect(cls=discord.VoiceClient)

        sink = BufferedVoiceSink(self)
        sink.attach_guild(ctx.guild.id)
        # vc.listen(sink)
        await ctx.reply(f"Connected to **{channel.name}**—speak when ready.", mention_author=False)

    @commands.command(name="leave")
    async def leave_voice(self, ctx: commands.Context):
        """Disconnect from voice."""
        if ctx.guild.voice_client:
            await ctx.guild.voice_client.disconnect(force=True)
            await ctx.reply("Disconnected from voice.", mention_author=False)

    def dispatch_utterance(self, guild: discord.Guild, user: discord.Member, wav_bytes: bytes) -> None:
        if guild.id in self._busy_guilds:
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

    @staticmethod
    def _can_encrypt_voice(vc: discord.VoiceClient | None) -> bool:
        if not vc or not vc.is_connected():
            return False
        conn = getattr(vc, "_connection", None)
        if conn is None:
            return False
        dave_ver = getattr(conn, "dave_protocol_version", 0) or 0
        if dave_ver == 0:
            return True
        can_encrypt = getattr(conn, "can_encrypt", None)
        if isinstance(can_encrypt, bool):
            return can_encrypt
        dave_sess = getattr(conn, "dave_session", None)
        return bool(dave_sess is not None and getattr(dave_sess, "ready", False))

    async def _send_tts_fallback(
        self,
        channel: discord.abc.Messageable | None,
        mp3_path: Path,
    ) -> None:
        if channel is None or not mp3_path.exists() or mp3_path.stat().st_size == 0:
            return
        await channel.send(file=discord.File(mp3_path, filename="cortana_reply.mp3"))

    async def _speak_reply(
        self,
        vc: discord.VoiceClient,
        reply_text: str,
        fallback_channel: discord.abc.Messageable | None = None,
    ):
        tmp_path = None
        try:
            voice_name = VOICE_NAME or os.getenv("CORTANA_TTS_VOICE", "en-US-JennyNeural")
            tts = edge_tts.Communicate(
                reply_text,
                voice_name,
                rate=VOICE_RATE,
                pitch=VOICE_PITCH,
            )
            with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as tmp:
                tmp_path = tmp.name
            await tts.save(tmp_path)

            if not self._can_encrypt_voice(vc):
                target = fallback_channel or (
                    self._text_channels.get(vc.guild.id)
                    if hasattr(self, "_text_channels") and vc.guild
                    else None
                )
                await self._send_tts_fallback(target, Path(tmp_path))
                return

            source = discord.FFmpegPCMAudio(tmp_path)
            done = asyncio.Event()

            def _after(err):
                if err:
                    asyncio.run_coroutine_threadsafe(
                        self.bot.log_error("Voice TTS After", err),
                        self.bot.loop,
                    )
                self.bot.loop.call_soon_threadsafe(done.set)

            if vc.is_playing():
                vc.stop()
            vc.play(source, after=_after)
            await asyncio.wait_for(done.wait(), timeout=30)
        except Exception as e:
            await self.bot.log_error("Voice TTS Playback", e)
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
                
    async def _handle_utterance(
        self,
        guild: discord.Guild,
        user: discord.Member,
        wav_bytes: bytes,
        fallback_channel: discord.abc.Messageable | None = None,
    ):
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
            if isinstance(vc, discord.VoiceClient):
                target_channel = fallback_channel
                if target_channel is None and hasattr(self, "_text_channels"):
                    target_channel = self._text_channels.get(guild.id)
                await self._speak_reply(vc, reply, fallback_channel=target_channel)
        except Exception as e:
            await self.bot.log_error("Voice Chat Pipeline", e)
        finally:
            self._busy_guilds.discard(guild.id)


async def setup(bot):
    await bot.add_cog(VoiceChatPlugin(bot))