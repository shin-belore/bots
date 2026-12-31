import time
import asyncio
import discord
from discord.ext import commands
from google.genai import types

import personality

MEMBER_ROLE_ID = 1582568428932440233
WELCOME_CHANNEL_ID = 1582568431272595581
WELCOME_DEDUPE_SECONDS = 300.0
WELCOME_DELAY_SECONDS = 120.0


class MemberWelcomePlugin(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.recent_welcomes: dict[int, float] = {}

    async def _is_still_verified_member(self, guild: discord.Guild, user_id: int) -> discord.Member | None:
        member = guild.get_member(user_id)
        if member is None:
            try:
                member = await guild.fetch_member(user_id)
            except discord.NotFound:
                return None
            except discord.HTTPException:
                return None

        if any(role.id == MEMBER_ROLE_ID for role in member.roles):
            return member
        return None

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

        await asyncio.sleep(WELCOME_DELAY_SECONDS)

        member = await self._is_still_verified_member(after.guild, after.id)
        if member is None:
            return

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
            mention=member.mention,
            display_name=member.display_name,
        )

        try:
            text, _emoji = await self.bot.generate_structured_reply(
                contents=[types.Content(role="user", parts=[types.Part.from_text(text=prompt)])],
                system_instruction=personality.SYSTEM_PROMPT,
                temperature=0.85,
            )
            if not text:
                return
            if len(text) > 1990:
                text = text[:1987] + "..."

            # Re-verify one last time right before typing/posting
            member = await self._is_still_verified_member(after.guild, after.id)
            if member is None:
                return

            if hasattr(self.bot, "human_pause"):
                await self.bot.human_pause(
                    channel,
                    prompt,
                    text,
                    min_read_delay=0.0,
                    max_read_delay=0.0,
                    min_type_delay=2.0,
                    max_type_delay=9.0,
                    chars_per_second=32.0,
                    allow_mid_pauses=True,
                )

            await channel.send(text, allowed_mentions=discord.AllowedMentions(users=[member]))
            if (sm := self.bot.get_cog("ServerMemoryPlugin")): await sm.log_bot_action(f"Welcomed {member.display_name} in #{channel.name}", guild_id=after.guild.id, channel_id=channel.id)
        except Exception as e:
            await self.bot.log_error("Welcome Greeting", e)


async def setup(bot):
    await bot.add_cog(MemberWelcomePlugin(bot))