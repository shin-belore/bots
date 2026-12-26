import os
import discord
from discord.ext import commands

GUILD_ID = int(os.environ["GUILD_ID"])
KICK_ROLE_ID = int(os.environ["KICK_ROLE_ID"])


class RoleKickPlugin(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        if after.guild.id != GUILD_ID:
            return

        had_role = any(role.id == KICK_ROLE_ID for role in before.roles)
        has_role = any(role.id == KICK_ROLE_ID for role in after.roles)

        if has_role and not had_role:
            try:
                await after.kick(reason="User said they do not agree with our rules")
                print(f"[RoleKick] Kicked {after} ({after.id}) for receiving role {KICK_ROLE_ID}.", flush=True)
            except discord.Forbidden as e:
                await self.bot.log_error("RoleKick Forbidden", e)
            except discord.HTTPException as e:
                await self.bot.log_error("RoleKick HTTP", e)


async def setup(bot: commands.Bot):
    await bot.add_cog(RoleKickPlugin(bot))