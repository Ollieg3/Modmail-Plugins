import os
import sys
import asyncio
import subprocess
from discord.ext import commands

_LOCAL_SITE = "/home/container/.local/lib/python3.14/site-packages"
if os.path.isdir(_LOCAL_SITE) and _LOCAL_SITE not in sys.path:
    sys.path.insert(0, _LOCAL_SITE)


def _load_openai():
    try:
        from openai import OpenAI
        return OpenAI
    except ImportError:
        try:
            subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pip",
                    "install",
                    "--disable-pip-version-check",
                    "-q",
                    "--prefix",
                    "/home/container/.local",
                    "openai>=1.0.0",
                ],
                check=True,
            )
            if os.path.isdir(_LOCAL_SITE) and _LOCAL_SITE not in sys.path:
                sys.path.insert(0, _LOCAL_SITE)
            from openai import OpenAI
            return OpenAI
        except Exception:
            return None


OpenAI = _load_openai()


SYSTEM_PROMPT = """You are the official support assistant for this Discord server.
You are replying directly to a member via Modmail DMs.
- Be polite, clear, and concise.
- Help answer their question or guide them on what information to provide for staff.
- Do not make up server rules, grant permissions, or promise ban/mute appeals—if a human moderator is needed, let them know a staff member will review their ticket shortly."""

# Preferred order when auto-selecting an available Groq text model
PREFERRED_MODEL_HINTS = (
    "llama-4-maverick",
    "llama-4-scout",
    "gpt-oss-120b",
    "gpt-oss-20b",
    "qwen",
    "llama-3.1-8b-instant",
    "llama",
)


class AITickets(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.coll = bot.api.get_plugin_partition(self)
        self.api_key = os.getenv("GROQ_API_KEY")
        self.env_model = os.getenv("GROQ_MODEL")
        self._resolved_model = None
        self.client = (
            OpenAI(
                api_key=self.api_key,
                base_url="https://api.groq.com/openai/v1",
            )
            if (OpenAI and self.api_key)
            else None
        )

        # True = hides bot/mod name in user DMs (like -areply)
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

    async def _get_saved_model(self):
        doc = await self.coll.find_one({"_id": "settings"})
        return doc.get("model") if doc else None

    async def _set_saved_model(self, model: str) -> None:
        self._resolved_model = model
        await self.coll.update_one(
            {"_id": "settings"},
            {"$set": {"model": model}},
            upsert=True,
        )

    def _discover_groq_model(self) -> str:
        """Query Groq's /models endpoint to pick a valid active chat model."""
        models_resp = self.client.models.list()
        available = [
            m.id
            for m in getattr(models_resp, "data", [])
            if getattr(m, "active", True)
            and not any(
                skip in m.id.lower()
                for skip in ("whisper", "guard", "tts", "embed", "safeguard")
            )
        ]
        if not available:
            return "llama-3.1-8b-instant"

        for hint in PREFERRED_MODEL_HINTS:
            for mid in available:
                if hint in mid.lower():
                    return mid
        return available[0]

    async def _get_model(self, force_refresh: bool = False) -> str:
        if not force_refresh:
            saved = await self._get_saved_model()
            if saved:
                return saved
            if self.env_model:
                return self.env_model
            if self._resolved_model:
                return self._resolved_model

        discovered = await asyncio.to_thread(self._discover_groq_model)
        self._resolved_model = discovered
        return discovered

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

    def _call_groq(self, model: str, prompt: str) -> str:
        res = self.client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            temperature=0.4,
            max_tokens=450,
        )
        return (res.choices[0].message.content or "").strip()

    async def _generate_with_retry(self, prompt: str) -> str:
        """Retry automatically on 429 rate limits or 404 deprecated models."""
        model = await self._get_model()
        delays = [3, 8, 15]

        for attempt in range(len(delays) + 1):
            try:
                return await asyncio.to_thread(self._call_groq, model, prompt)
            except Exception as exc:
                err = str(exc).lower()
                # If the model was deprecated/not found, auto-discover an active model and retry
                if ("404" in err or "model_not_found" in err or "does not exist" in err) and attempt == 0:
                    model = await self._get_model(force_refresh=True)
                    await self._set_saved_model(model)
                    continue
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

        if not await self._is_enabled():
            return
        if OpenAI is None:
            await thread.channel.send(
                "⚠️ Could not load/install `openai`. Check container pip/network access."
            )
            return
        if not self.client:
            await thread.channel.send("⚠️ `GROQ_API_KEY` is not set in the environment.")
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
        pkg_ok = OpenAI is not None
        key_status = "Configured" if self.api_key else "Missing `GROQ_API_KEY`"
        current_model = await self._get_model() if self.client else "N/A"
        await ctx.send(
            f"**AI Auto-Responder (Groq):** `{status}` | Model: `{current_model}` | "
            f"`openai` pkg: `{'OK' if pkg_ok else 'Missing'}` | Key: `{key_status}`\n"
            f"Commands: `{ctx.prefix}aiticket toggle`, `{ctx.prefix}aiticket on`, "
            f"`{ctx.prefix}aiticket off`, `{ctx.prefix}aiticket model <name>`"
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

    @aiticket.command(name="model")
    @commands.has_permissions(manage_messages=True)
    async def aiticket_model(self, ctx, model_name: str = None):
        """Set a specific Groq model or pass 'auto' to auto-detect."""
        if not model_name:
            current = await self._get_model() if self.client else "N/A"
            await ctx.send(f"Current Groq model: `{current}`")
            return
        if model_name.lower() == "auto":
            await self.coll.update_one(
                {"_id": "settings"},
                {"$unset": {"model": ""}},
                upsert=True,
            )
            discovered = await self._get_model(force_refresh=True)
            await ctx.send(f"Groq model reset to auto-detect (`{discovered}`).")
            return
        await self._set_saved_model(model_name)
        await ctx.send(f"Groq model updated to `{model_name}`.")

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
