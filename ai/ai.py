import json
import logging
import os
from typing import Optional

import aiohttp
from discord.ext import commands

from core import checks
from core.models import PermissionLevel

try:
    from .config import Config
except ImportError:
    Config = None

logger = logging.getLogger(__name__)


class OpenAIResponder(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.db = bot.api.get_plugin_partition(self)
        env_key = os.getenv("OPENAI_API_KEY", "").strip()
        cfg_key = getattr(Config, "OPENAI_API_KEY", "").strip() if Config else ""
        self.api_key = env_key or cfg_key
        self.model = os.getenv("OPENAI_MODEL", getattr(Config, "OPENAI_MODEL", "gpt-4o-mini") if Config else "gpt-4o-mini")
        self.enabled = False
        self.rules = []
        self.examples = []
        self.session: Optional[aiohttp.ClientSession] = None
        self.bot.loop.create_task(self._load())

    async def _load(self):
        await self.bot.wait_until_ready()
        self.session = aiohttp.ClientSession()
        doc = await self.db.find_one({"_id": "settings"})
        if doc:
            self.enabled = doc.get("enabled", self.enabled)
            self.rules = doc.get("rules", self.rules)
            self.examples = doc.get("examples", self.examples)
            if doc.get("api_key"):
                self.api_key = doc["api_key"]
            if doc.get("model"):
                self.model = doc["model"]

    async def _save(self):
        await self.db.find_one_and_update(
            {"_id": "settings"},
            {
                "$set": {
                    "enabled": self.enabled,
                    "rules": self.rules,
                    "examples": self.examples,
                    "api_key": self.api_key,
                    "model": self.model,
                }
            },
            upsert=True,
        )

    def cog_unload(self):
        if self.session and not self.session.closed:
            self.bot.loop.create_task(self.session.close())

    def _build_messages(self, user_text: str) -> list:
        rules_text = "\n".join(f"{i + 1}. {r}" for i, r in enumerate(self.rules)) or "None yet."
        examples_text = "\n".join(
            f"- Q: {e['question']} | A: {e['answer']}" for e in self.examples[-8:]
        ) or "None yet."

        system_prompt = (
            "You are a helpful support assistant. Answer using the rules and learned examples below.\n"
            "If a question is outside your rules/examples or you are unsure, reply ONLY with: HANDOFF\n\n"
            f"Rules:\n{rules_text}\n\n"
            f"Learned Examples:\n{examples_text}"
        )
        return [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_text},
        ]

    @commands.Cog.listener()
    async def on_message(self, message):
        if message.author.bot or not self.enabled:
            return

        prefix = self.bot.prefix
        if message.content.startswith(prefix):
            return

        logger.info("Received a message: %s", message.content)
        reply = await self.get_openai_response(self._build_messages(message.content))
        if reply and reply.strip().upper() != "HANDOFF":
            await message.channel.send(reply)

    async def get_openai_response(self, messages: list) -> Optional[str]:
        if not self.api_key or not self.session:
            logger.warning("OPENAI_API_KEY is not set.")
            return None

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": self.model,
            "messages": messages,
            "max_tokens": 250,
            "temperature": 0.2,
        }

        try:
            async with self.session.post(
                "https://api.openai.com/v1/chat/completions",
                headers=headers,
                json=payload,
                timeout=20,
            ) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    logger.info("OpenAI API response received.")
                    return data["choices"][0]["message"]["content"].strip()
                logger.error("OpenAI API request failed with status %s", resp.status)
                return None
        except Exception as e:
            logger.exception("Exception occurred while calling OpenAI API: %s", e)
            return None

    @commands.command(name="aitoggle")
    @checks.has_permissions(PermissionLevel.ADMINISTRATOR)
    async def aitoggle(self, ctx, state: Optional[str] = None):
        """Toggle the AI responder on or off."""
        if state is None:
            self.enabled = not self.enabled
        elif state.lower() in ("on", "true", "1", "enable", "enabled"):
            self.enabled = True
        elif state.lower() in ("off", "false", "0", "disable", "disabled"):
            self.enabled = False
        else:
            return await ctx.send(f"Usage: `{ctx.prefix}aitoggle on` or `{ctx.prefix}aitoggle off`")

        await self._save()
        await ctx.send(f"AI responder is now **{'ON' if self.enabled else 'OFF'}**.")

    @commands.command(name="ailearn")
    @checks.has_permissions(PermissionLevel.MODERATOR)
    async def ailearn(self, ctx, *, entry: str):
        """Teach a Q&A pair: [p]ailearn <question> | <answer>"""
        if "|" not in entry:
            return await ctx.send(f"Usage: `{ctx.prefix}ailearn <question> | <answer>`")
        question, answer = [part.strip() for part in entry.split("|", 1)]
        if not question or not answer:
            return await ctx.send(f"Usage: `{ctx.prefix}ailearn <question> | <answer>`")

        self.examples.append({"question": question, "answer": answer})
        await self._save()
        await ctx.send(f"Learned example **#{len(self.examples)}**.")

    @commands.command(name="airule")
    @checks.has_permissions(PermissionLevel.MODERATOR)
    async def airule(self, ctx, *, rule: str):
        """Add a rule for the AI to follow."""
        self.rules.append(rule.strip())
        await self._save()
        await ctx.send(f"Added rule **#{len(self.rules)}**.")


async def setup(bot):
    await bot.add_cog(OpenAIResponder(bot))
    logger.info("OpenAIResponder Cog added to bot")
