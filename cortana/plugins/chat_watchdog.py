import asyncio
import discord
from discord.ext import commands
from google.genai import types

import personality

CHAT_CHANNEL_ID = 1582568432254189786
UNANSWERED_DELAY_SECONDS = 15 * 60


class ChatWatchdogPlugin(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.pending_followups: dict[int, asyncio.Task] = {}

    def cog_unload(self):
        self._cancel_pending()

    def _cancel_pending(self):
        for task in self.pending_followups.values():
            if not task.done():
                task.cancel()
        self.pending_followups.clear()

    async def _wait_and_engage(self, channel_id: int, message_id: int, display_name: str, content: str):
        try:
            await asyncio.sleep(UNANSWERED_DELAY_SECONDS)

            channel = self.bot.get_channel(channel_id)
            if channel is None:
                try:
                    channel = await self.bot.fetch_channel(channel_id)
                except discord.HTTPException:
                    return
            if not isinstance(channel, discord.TextChannel):
                return

            try:
                orig = await channel.fetch_message(message_id)
            except discord.NotFound:
                return
            except discord.HTTPException as e:
                await self.bot.log_error("Follow-Up Fetch", e)
                return

            async for newer in channel.history(limit=5, after=orig):
                if newer.id != orig.id:
                    return

            prompt = personality.FOLLOWUP_ENGAGEMENT_PROMPT.format(
                display_name=display_name,
                content=content[:500],
            )

            text, emoji = await self.bot.generate_structured_reply(
                contents=[types.Content(role="user", parts=[types.Part.from_text(text=prompt)])],
                system_instruction=personality.SYSTEM_PROMPT,
                temperature=0.85,
            )
            if not text:
                return
            if len(text) > 1990:
                text = text[:1987] + "..."

            self.bot.chat_histories[channel_id].append(
                types.Content(role="model", parts=[types.Part.from_text(text=text)])
            )
            if hasattr(self.bot, "human_pause"):
                await self.bot.human_pause(
                    channel,
                    content,
                    text,
                    min_read_delay=1.0,
                    max_read_delay=3.0,
                    min_type_delay=2.0,
                    max_type_delay=10.0,
                    chars_per_second=30.0,
                    allow_mid_pauses=True,
                )
            await channel.send(text, allowed_mentions=discord.AllowedMentions.none())
            if (sm := self.bot.get_cog("ServerMemoryPlugin")):
                await sm.log_bot_action(
                    f"Followed up with {display_name} in #{channel.name}",
                    guild_id=channel.guild.id,
                    channel_id=channel.id,
                )
            if emoji:
                try:
                    await orig.add_reaction(emoji)
                except discord.HTTPException:
                    pass
        except asyncio.CancelledError:
            return
        except Exception as e:
            await self.bot.log_error("Unanswered Message Follow-Up", e)
        finally:
            self.pending_followups.pop(message_id, None)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or message.channel.id != CHAT_CHANNEL_ID:
            return

        # Any human activity in the chat channel cancels prior unanswered timers
        self._cancel_pending()

        is_mentioned = (self.bot.user in message.mentions) if self.bot.user else False
        is_replied = False if is_mentioned else await self.bot.is_reply_to_bot(message)
        if is_mentioned or is_replied:
            return

        clean_preview = message.content.strip() or "[attachment/embed]"
        task = asyncio.create_task(
            self._wait_and_engage(
                channel_id=message.channel.id,
                message_id=message.id,
                display_name=message.author.display_name,
                content=clean_preview,
            )
        )
        self.pending_followups[message.id] = task


async def setup(bot):
    await bot.add_cog(ChatWatchdogPlugin(bot))