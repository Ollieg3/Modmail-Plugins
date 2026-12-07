import asyncio
import discord
from discord.ext import commands

from core import checks
from core.models import PermissionLevel


class Rename(commands.Cog):
    """Rename the current Modmail thread channel."""

    def __init__(self, bot):
        self.bot = bot

    @commands.command()
    @checks.has_permissions(PermissionLevel.SUPPORTER)
    @checks.thread_only()
    @commands.bot_has_permissions(manage_channels=True)
    async def rename(self, ctx, *, new_name: str):
        clean_name = new_name.strip().lower().replace(" ", "-")[:100]
        if not clean_name:
            embed = discord.Embed(
                description="Please provide a valid channel name.",
                color=self.bot.error_color,
            )
            await ctx.send(embed=embed)
            return

        try:
            await asyncio.wait_for(ctx.channel.edit(name=clean_name), timeout=5.0)
            embed = discord.Embed(
                description=f"Thread renamed to **{clean_name}**.",
                color=self.bot.main_color,
            )
            await ctx.send(embed=embed)
        except asyncio.TimeoutError:
            embed = discord.Embed(
                description="Rate limited by Discord (max 2 channel renames every 10 minutes). Try again shortly.",
                color=self.bot.error_color,
            )
            await ctx.send(embed=embed)

    @rename.error
    async def rename_error(self, ctx, error):
        if isinstance(error, commands.CheckFailure):
            # Ignore if used outside a thread or without Modmail permission
            if not getattr(ctx, "thread", None):
                return
            msg = "You do not have permission to use this command."
        elif isinstance(error, commands.BotMissingPermissions):
            msg = "I need the **Manage Channels** permission to rename this thread."
        elif isinstance(error, commands.MissingRequiredArgument):
            msg = f"Usage: `{ctx.prefix}rename <new-name>`"
        elif isinstance(error, discord.HTTPException):
            msg = "Failed to rename thread."
        else:
            return

        embed = discord.Embed(description=msg, color=self.bot.error_color)
        await ctx.send(embed=embed)


async def setup(bot):
    await bot.add_cog(Rename(bot))
