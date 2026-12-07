import os
import asyncio
from discord.ext import commands
from openai import OpenAI


SYSTEM_PROMPT = """You are the official support assistant for this Discord server.
You are replying directly to a member via Modmail DMs.
- Be polite, clear, and concise.
- Help answer their question or guide them on what information to provide for staff.
- Do not make up server rules, grant permissions, or promise ban/mute appeals—if a human moderator is needed, let them know a staff member will review their ticket shortly."""


class AITickets(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.coll = bot.api.get_plugin_partition(self)
        self.api_key = os.getenv("GROQ_API_KEY")
        # Fast free-tier Groq model (30 RPM free, no credit card needed)
        self.model = os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile")
        self.client = (
            OpenAI(
                api_key=self.api_key,
                base_url="https://api.groq.com/openai/v1",
            )
            if self.api_key
            else None
        )

        # True = hides bot/mod name in user DMs (like ?areply)
        self.anonymous_reply = True
        # Waits 5s to bundle rapid consecutive user messages into 1 API call
        self.debounce_seconds = 5.0
        self._pending_tasks = {}
        self._pending_messages = {}

    async def _is_enabled(self) -> bool:
        """Return whether AI auto-response is enabled (defaults to True)."""
        doc = await self.coll.find_one({"_id": "settings"})
        if not doc:
            return True
        return bool(doc.get("enabled", True))

    async def _set_enabled(self, enabled: bool) -> None:
        await self.coll.update_one(
            {"_id": "settings"},
            {"$set": {"enabled": enabled}},
            upsert=True,
        )

    async def _build_conversation_context(self, thread, latest_text: str) -> str:
        history_lines = []
        try:
            async for msg in thread.channel.history(limit=10, oldest_first=False):
                if msg.embeds:
                    emb = msg.embeds[0]
                    author = emb.author.name if emb.author and emb.author.name else "Message"
                    desc = (emb.description or "").strip()
                    if desc:
                        history_lines.append(f"{author}: {desc}")
                elif msg.content and not msg.content.startswith(self.bot.prefix):
                    history_lines.append(f"{msg.author.display_name}: {msg.content.strip()}")
        except Exception:
            pass

        history_lines.reverse()
        if history_lines:
            context_block = "\n".join(history_lines[-6:])
            return (
                f"User: {thread.recipient}\n"
                f"Recent Ticket History:\n{context_block}\n\n"
                f"Latest User Message:\n{latest_text}"
            )
        return f"User: {thread.recipient}\nUser Message:\n{latest_text}"

    def _call_groq(self, prompt: str) -> str:
        res = self.client.chat.completions.create(
            model=self.model,
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            temperature=0.4,
            max_tokens=450,
        )
        return (res.choices[0].message.content or "").strip()

    async def _generate_with_retry(self, prompt: str) -> str:
        """Retry automatically if Groq ever hits a 429 rate limit."""
        delays = [3, 8, 15]
        for attempt in range(len(delays) + 1):
            try:
                return await asyncio.to_thread(self._call_groq, prompt)
            except Exception as exc:
                err = str(exc).lower()
                if ("429" in err or "rate_limit" in err) and attempt < len(delays):
                    await asyncio.sleep(delays[attempt])
                    continue
                raise

    def _queue_user_message(self, thread, text: str) -> None:
        text = text.strip()
        if not text:
            return

        chan_id = thread.channel.id
        self._pending_messages.setdefault(chan_id, []).append(text)

        existing = self._pending_tasks.get(chan_id)
        if existing and not existing.done():
            existing.cancel()

        self._pending_tasks[chan_id] = asyncio.create_task(self._flush_after_delay(thread))

    async def _flush_after_delay(self, thread) -> None:
        chan_id = thread.channel.id
        try:
            await asyncio.sleep(self.debounce_seconds)
        except asyncio.CancelledError:
            return

        messages = self._pending_messages.pop(chan_id, [])
        self._pending_tasks.pop(chan_id, None)
        if not messages:
            return

        if not await self._is_enabled() or not self.client:
            return

        combined_text = "\n".join(messages)
        prompt = await self._build_conversation_context(thread, combined_text)

        try:
            async with thread.channel.typing():
                reply_text = await self._generate_with_retry(prompt)
        except Exception as exc:
            await thread.channel.send(f"⚠️ Groq auto-reply failed: `{exc}`")
            return

        if reply_text:
            await thread.reply(
                self.bot.user,
                reply_text[:1900],
                anonymous=self.anonymous_reply,
            )

    @commands.group(name="aiticket", aliases=["ai"], invoke_without_command=True)
    @commands.has_permissions(manage_messages=True)
    async def aiticket(self, ctx):
        """Show AI auto-responder status and commands."""
        enabled = await self._is_enabled()
        status = "ON" if enabled else "OFF"
        key_status = "Configured" if self.client else "Missing `GROQ_API_KEY`"
        await ctx.send(
            f"**AI Auto-Responder (Groq):** `{status}` | Model: `{self.model}` | Key: `{key_status}`\n"
            f"Use `{ctx.prefix}aiticket toggle`, `{ctx.prefix}aiticket on`, or `{ctx.prefix}aiticket off`."
        )

    @aiticket.command(name="toggle")
    @commands.has_permissions(manage_messages=True)
    async def aiticket_toggle(self, ctx):
        new_state = not await self._is_enabled()
        await self._set_enabled(new_state)
        await ctx.send(f"AI Auto-Responder is now **{'ON' if new_state else 'OFF'}**.")

    @aiticket.command(name="on", aliases=["enable"])
    @commands.has_permissions(manage_messages=True)
    async def aiticket_on(self, ctx):
        await self._set_enabled(True)
        await ctx.send("AI Auto-Responder is now **ON**.")

    @aiticket.command(name="off", aliases=["disable"])
    @commands.has_permissions(manage_messages=True)
    async def aiticket_off(self, ctx):
        await self._set_enabled(False)
        await ctx.send("AI Auto-Responder is now **OFF**.")

    @commands.Cog.listener()
    async def on_thread_ready(self, thread, creator, category, initial_message):
        if initial_message:
            self._queue_user_message(thread, initial_message.content or "")

    @commands.Cog.listener()
    async def on_thread_reply(self, thread, from_mod, message, anonymous, plain):
        if not from_mod and message:
            self._queue_user_message(thread, message.content or "")


async def setup(bot):
    await bot.add_cog(AITickets(bot))
