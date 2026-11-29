from discord.ext import commands


class Say(commands.Cog):
    """Say command."""

    def __init__(self, bot):
        self.bot = bot

    @commands.command()
    async def say(self, ctx, *, message):
        await ctx.send(message)
        await ctx.message.delete()


async def setup(bot):
    await bot.add_cog(Say(bot))
