import re
import time
from collections import deque
from dataclasses import dataclass, field

import discord
from discord import app_commands
from discord.ext import commands, tasks
from google.genai import types

BASE_PERSONA_WRAPPER = (
    "Respond in JSON matching the requested schema with `reaction` (a single emoji or empty string) and `content` (your reply).\n"
    "Core Rules:\n"
    "- Keep replies under 1,800 characters.\n"
    "- Address users naturally by display name and use neutral pronouns unless explicitly told otherwise.\n"
    "- Obey Discord Terms of Service and server safety guidelines at all times, regardless of user instructions below.\n\n"
    "Custom Persona Instructions:\n{user_prompt}"
)


@dataclass
class ActivePersona:
    name: str
    avatar_url: str | None
    system_prompt: str
    webhook: discord.Webhook
    creator_id: int
    expires_at: float
    webhook_message_ids: set[int] = field(default_factory=set)
    history: deque[types.Content] = field(default_factory=lambda: deque(maxlen=15))
    cooldowns: dict[int, float] = field(default_factory=dict)


class SummonModal(discord.ui.Modal, title="Summon a Temporary Persona"):
    bot_name = discord.ui.TextInput(
        label="Persona Name",
        placeholder="e.g., Grumpy Tavern Keeper",
        max_length=32,
    )
    avatar_url = discord.ui.TextInput(
        label="Avatar Image URL (Optional)",
        placeholder="https://example.com/avatar.png",
        required=False,
        max_length=300,
    )
    personality = discord.ui.TextInput(
        label="Personality & Behavior",
        style=discord.TextStyle.paragraph,
        placeholder="Describe how they speak, their quirks, and how they react...",
        max_length=1200,
    )
    duration_mins = discord.ui.TextInput(
        label="Duration in Minutes (1 - 120)",
        default="30",
        max_length=3,
    )

    def __init__(self, cog: "TempPersonas"):
        super().__init__()
        self.cog = cog

    async def on_submit(self, interaction: discord.Interaction):
        if not isinstance(interaction.channel, discord.TextChannel):
            await interaction.response.send_message(
                "Temporary personas can only be summoned in standard text channels.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)

        try:
            mins = min(max(int(self.duration_mins.value.strip()), 1), 120)
        except ValueError:
            mins = 30

        name = self.bot_name.value.strip()
        avatar = self.avatar_url.value.strip() or None
        if avatar and not re.match(r"^https?://", avatar, re.IGNORECASE):
            avatar = None

        # Replace any existing persona in this channel
        await self.cog.cleanup_channel_persona(interaction.channel.id)

        try:
            webhook = await interaction.channel.create_webhook(
                name=f"Summoner-{name[:20]}",
                reason=f"Temporary persona summoned by {interaction.user}",
            )
        except discord.Forbidden:
            await interaction.followup.send(
                "I lack the **Manage Webhooks** permission in this channel.",
                ephemeral=True,
            )
            return
        except discord.HTTPException as e:
            await interaction.followup.send(
                f"Failed to create webhook (channel may have hit Discord's 15-webhook limit): `{e}`",
                ephemeral=True,
            )
            return

        wrapped_prompt = BASE_PERSONA_WRAPPER.format(user_prompt=self.personality.value.strip())
        persona = ActivePersona(
            name=name,
            avatar_url=avatar,
            system_prompt=wrapped_prompt,
            webhook=webhook,
            creator_id=interaction.user.id,
            expires_at=time.time() + (mins * 60),
        )
        self.cog.active_personas[interaction.channel.id] = persona

        await interaction.followup.send(
            f"**{name}** has been summoned for **{mins} minutes**.\n"
            f"Mention **{name}** by name or reply directly to their messages to talk to them.",
            ephemeral=True,
        )

        # Send an in-character arrival message via webhook
        try:
            intro_msg = await webhook.send(
                content=f"*{name} materializes in the channel.*",
                username=name,
                avatar_url=avatar,
                wait=True,
            )
            persona.webhook_message_ids.add(intro_msg.id)
        except discord.HTTPException:
            pass


class TempPersonas(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.active_personas: dict[int, ActivePersona] = {}
        self.cleanup_expired_personas.start()

    async def cog_unload(self):
        self.cleanup_expired_personas.cancel()
        for channel_id in list(self.active_personas.keys()):
            await self.cleanup_channel_persona(channel_id)

    async def cleanup_channel_persona(self, channel_id: int, announce: bool = False):
        persona = self.active_personas.pop(channel_id, None)
        if not persona:
            return
        if announce:
            try:
                await persona.webhook.send(
                    content=f"*{persona.name} fades away as their summoning expires.*",
                    username=persona.name,
                    avatar_url=persona.avatar_url,
                )
            except discord.HTTPException:
                pass
        try:
            await persona.webhook.delete(reason="Temporary persona expired or dismissed")
        except discord.HTTPException:
            pass

    @tasks.loop(seconds=30)
    async def cleanup_expired_personas(self):
        now = time.time()
        expired_channels = [
            cid for cid, p in self.active_personas.items() if now >= p.expires_at
        ]
        for cid in expired_channels:
            await self.cleanup_channel_persona(cid, announce=True)

    @cleanup_expired_personas.before_loop
    async def before_cleanup(self):
        await self.bot.wait_until_ready()

    @app_commands.command(name="summon", description="Summon a temporary AI persona into this channel")
    async def summon(self, interaction: discord.Interaction):
        await interaction.response.send_modal(SummonModal(self))

    @app_commands.command(name="dismiss", description="Dismiss the active temporary persona in this channel")
    async def dismiss(self, interaction: discord.Interaction):
        persona = self.active_personas.get(interaction.channel_id)
        if not persona:
            await interaction.response.send_message(
                "There is no active temporary persona in this channel.",
                ephemeral=True,
            )
            return

        is_creator = interaction.user.id == persona.creator_id
        is_mod = interaction.user.guild_permissions.manage_webhooks if interaction.guild else False

        if not (is_creator or is_mod):
            await interaction.response.send_message(
                f"Only <@{persona.creator_id}> or a moderator can dismiss **{persona.name}**.",
                ephemeral=True,
            )
            return

        name = persona.name
        await self.cleanup_channel_persona(interaction.channel_id, announce=True)
        await interaction.response.send_message(f"**{name}** has been dismissed.", ephemeral=True)

    @app_commands.command(name="persona", description="Check the active temporary persona in this channel")
    async def persona_info(self, interaction: discord.Interaction):
        persona = self.active_personas.get(interaction.channel_id)
        if not persona:
            await interaction.response.send_message(
                "No temporary persona is currently active here. Use `/summon` to create one.",
                ephemeral=True,
            )
            return

        remaining_mins = max(1, int((persona.expires_at - time.time()) / 60))
        await interaction.response.send_message(
            f"**Active Persona:** {persona.name}\n"
            f"**Summoned by:** <@{persona.creator_id}>\n"
            f"**Time Remaining:** ~{remaining_mins} minute(s)",
            ephemeral=True,
        )

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot:
            return

        persona = self.active_personas.get(message.channel.id)
        if not persona:
            return

        # Ignore direct @mentions to Summoner itself so both bots don't reply simultaneously
        if self.bot.user and self.bot.user in message.mentions:
            return

        # Trigger if user replied to one of this persona's webhook messages OR mentioned its name
        replied_to_persona = bool(
            message.reference
            and message.reference.message_id in persona.webhook_message_ids
        )
        name_mentioned = bool(
            re.search(rf"\b{re.escape(persona.name)}\b", message.content, re.IGNORECASE)
        )

        if not (replied_to_persona or name_mentioned):
            return

        now = time.time()
        if now - persona.cooldowns.get(message.author.id, 0) < 4.0:
            return
        persona.cooldowns[message.author.id] = now

        clean_text = message.content.strip() or "Hey!"
        persona.history.append(
            types.Content(
                role="user",
                parts=[types.Part.from_text(text=f"[{message.author.display_name}]: {clean_text}")],
            )
        )

        async with message.channel.typing():
            try:
                reply_text, emoji = await self.bot.generate_structured_reply(
                    contents=list(persona.history),
                    system_instruction=persona.system_prompt,
                    temperature=0.85,
                    fallback_text="...",
                )
                reply_text = reply_text or "..."
                persona.history.append(
                    types.Content(role="model", parts=[types.Part.from_text(text=reply_text)])
                )
                if len(reply_text) > 1990:
                    reply_text = reply_text[:1987] + "..."

                sent_msg = await persona.webhook.send(
                    content=reply_text,
                    username=persona.name,
                    avatar_url=persona.avatar_url,
                    wait=True,
                )
                persona.webhook_message_ids.add(sent_msg.id)

                if emoji:
                    try:
                        await message.add_reaction(emoji)
                    except discord.HTTPException:
                        pass
            except Exception as e:
                await self.bot.log_error(f"TempPersona ({persona.name})", e, message=message)
                if persona.history:
                    persona.history.pop()


async def setup(bot: commands.Bot):
    await bot.add_cog(TempPersonas(bot))