import time
import asyncio
import discord
from discord.ext import commands
from google.genai import types

import personality

MEMBER_ROLE_ID = 1582568428932440233
WELCOME_CHANNEL_ID = 1582568431272595581
WELCOME_DEDUPE_SECONDS = 300.0


class MemberWelcomePlugin(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.recent_welcomes: dict[int, float] = {}

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        if after.bot:
            return

        before_role_ids = {r.id for r in before.roles}
        after_role_ids = {r.id for r in after.roles}

        if MEMBER_ROLE_ID in before_role_ids or MEMBER_ROLE_ID not in after_role_ids:
            return

        now = time.time()
        if now - self.recent_welcomes.get(after.id, 0.0) < WELCOME_DEDUPE_SECONDS:
            return
        self.recent_welcomes[after.id] = now

        channel = self.bot.get_channel(WELCOME_CHANNEL_ID)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(WELCOME_CHANNEL_ID)
            except discord.HTTPException as e:
                await self.bot.log_error("Welcome Channel Fetch", e)
                return

        if not isinstance(channel, discord.abc.Messageable):
            return

        prompt = personality.WELCOME_GREETING_PROMPT.format(
            mention=after.mention,
            display_name=after.display_name,
        )

        try:
            text, emoji = await self.bot.generate_structured_reply(
                contents=[types.Content(role="user", parts=[types.Part.from_text(text=prompt)])],
                system_instruction=personality.SYSTEM_PROMPT,
                temperature=0.85,
            )
            if not text:
                return
            if len(text) > 1990:
                text = text[:1987] + "..."

            await asyncio.sleep(2)
            sent = await channel.send(text, allowed_mentions=discord.AllowedMentions(users=[after]))
            if emoji:
                try:
                    await sent.add_reaction(emoji)
                except discord.HTTPException:
                    pass
        except Exception as e:
            await self.bot.log_error("Welcome Greeting", e)


async def setup(bot):
    await bot.add_cog(MemberWelcomePlugin(bot))