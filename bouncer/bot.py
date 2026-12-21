import discord
import os

intents = discord.Intents.default()
intents.members = True
client = discord.Client(intents=intents)

SERVER_ID = 1582568428768858174
KICK_ROLE_ID = 1582568428932440235

@client.event
async def on_ready():
    print(f"Logged in as {client.user}")

@client.event
async def on_member_update(before: discord.Member, after: discord.Member):
    if after.guild.id != SERVER_ID:
        return

    # Check if the specific role ID was just added
    had_role = any(role.id == KICK_ROLE_ID for role in before.roles)
    has_role = any(role.id == KICK_ROLE_ID for role in after.roles)

    if has_role and not had_role:
        try:
            await after.kick(reason="User said they do not agree with our rules")
            print(f"Kicked {after} ({after.id}) for receiving the kick role.")
        except discord.Forbidden:
            print(f"Failed to kick {after}: Missing 'Kick Members' permission or target's role is higher than mine.")
        except discord.HTTPException as e:
            print(f"Failed to kick {after} due to an API error: {e}")

client.run(os.environ["DISCORD_TOKEN"])