import os
import discord
from discord.ext import commands

WATCH_CHANNEL_ID = int(os.environ["WATCH_CHANNEL_ID"])


class ChannelWatchPlugin(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.seen_in_channel: set[tuple[int, int]] = set()

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or message.channel.id != WATCH_CHANNEL_ID:
            return

        key = (message.channel.id, message.author.id)
        if key in self.seen_in_channel:
            return
        self.seen_in_channel.add(key)

        try:
            await message.add_reaction("👀")
        except discord.HTTPException as e:
            await self.bot.log_error("ChannelWatch Reaction", e, message=message)


async def setup(bot: commands.Bot):
    await bot.add_cog(ChannelWatchPlugin(bot))