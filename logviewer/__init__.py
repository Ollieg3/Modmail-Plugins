from .logviewer import CustomLogviewer


async def setup(bot):
    await bot.add_cog(CustomLogviewer(bot))
