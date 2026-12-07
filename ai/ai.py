import os
import sys
import json
import asyncio
from datetime import datetime, timezone
import discord
from discord.ext import commands

_LOCAL_SITE = "/home/container/.local/lib/python3.14/site-packages"
if os.path.isdir(_LOCAL_SITE) and _LOCAL_SITE not in sys.path:
    sys.path.insert(0, _LOCAL_SITE)

try:
    from openai import OpenAI
except ImportError:
    OpenAI = None


PREFERRED_MODEL_HINTS = (
    "llama-4-maverick",
    "llama-4-scout",
    "gpt-oss-120b",
    "gpt-oss-20b",
    "qwen",
    "llama-3.1-8b-instant",
    "llama",
)


TEACH_PARSER_PROMPT = """You classify a Discord staff member's `-aiticket teach` instruction into structured bot configuration.
Respond with VALID JSON ONLY using one of these three types:

1. If the instruction tells the bot to greet/welcome users when a new ticket opens (optionally naming a snippet or alias like `-greeting` or `welcome`):
{
  "type": "greeting",
  "snippet": "name_without_prefix_or_empty"
}

2. If the instruction tells the bot what to do when a user asks about a specific topic/intent (such as appeals, reports, bugs, partnerships) AND mentions using a snippet/alias, moving to a category, or pinging a role:
{
  "type": "route",
  "name": "short_one_word_key",
  "snippet": "name_without_prefix_or_null",
  "category_id": "digits_or_null",
  "role_id": "digits_or_null",
  "description": "Clear description of when this route triggers"
}

3. Otherwise (any normal rule, FAQ, game info, link, or general instruction):
{
  "type": "fact",
  "fact": "Clean, concise statement of the rule or fact"
}
"""


LEARN_EXTRACTOR_PROMPT = """You extract reusable support knowledge from resolved Discord Modmail tickets.
Read the ticket transcript below and determine if a staff member provided a clear, reusable answer, rule clarification, or fix that would help future members with the same question.

Rules:
- If the ticket is private/one-off (a specific user's ban appeal, a report against a specific player, personal drama, or unresolved), output ONLY: NONE
- Otherwise, output ONE concise, self-contained bullet point (1-2 sentences max) stating the question/issue and the official answer/solution. Do not include usernames or private details."""


def build_system_prompt(server_info: str, learned_items: list[str], routes: dict, greeting_sent: bool = False) -> str:
    base_section = server_info.strip() if server_info.strip() else "No server overview set yet."
    learned_section = (
        "\n".join(f"- {item}" for item in learned_items[-40:])
        if learned_items
        else "None yet."
    )
    route_lines = (
        "\n".join(
            f'- "{key}": {cfg.get("description", "")}'
            for key, cfg in routes.items()
        )
        if routes
        else "None."
    )

    greeting_note = (
        "- An automatic welcome greeting was ALREADY just sent to the user asking how we can help. "
        "If the user ONLY said a generic greeting like 'hi', 'hello', 'yo', or 'help' with no actual question yet, "
        'set "reply" to "" (empty string) so we do not double-greet them! Otherwise, answer their question directly without repeating the greeting.'
        if greeting_sent
        else ""
    )

    return f"""You are the official support assistant for this Discord server/group.
You are replying directly to a member via Modmail DMs.

YOU MUST RESPOND WITH VALID JSON ONLY in this exact format:
{{
  "route": "none",
  "needs_staff": false,
  "reply": "Your message to the user here"
}}

RULES FOR "route":
- Check if the user's message matches one of these configured workflow routes:
{route_lines}
- If it matches, set "route" to that exact route key and "needs_staff" to true.
- Otherwise set "route" to "none".

RULES FOR "reply" AND "needs_staff":
1. Rely ONLY on the Server Info, Learned Knowledge, and current ticket conversation.
2. NEVER guess or invent game mechanics, dates, ranks, perks, refunds, or rule outcomes.
3. If the question is NOT answered below or requires human staff action, set "needs_staff": true and write a polite message letting them know a member of staff will assist them shortly (optionally asking 1-2 brief clarifying questions if helpful).
4. Keep "reply" friendly, clear, and concise.
{greeting_note}

SERVER & RULES INFO:
{base_section}

LEARNED KNOWLEDGE (From Staff & Past Tickets):
{learned_section}
"""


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

        self.anonymous_reply = True
        self.debounce_seconds = 5.0
        self._pending_tasks = {}
        self._pending_messages = {}
        self._mod_active_channels = set()
        self._greeted_channels = set()

    # -------------------- DATABASE HELPERS --------------------

    async def _get_settings(self) -> dict:
        doc = await self.coll.find_one({"_id": "settings"})
        return doc or {}

    async def _update_settings(self, fields: dict) -> None:
        await self.coll.update_one(
            {"_id": "settings"},
            {"$set": fields},
            upsert=True,
        )

    async def _is_enabled(self) -> bool:
        settings = await self._get_settings()
        return bool(settings.get("enabled", True))

    async def _is_autolearn_enabled(self) -> bool:
        settings = await self._get_settings()
        return bool(settings.get("autolearn", True))

    async def _get_server_info(self) -> str:
        settings = await self._get_settings()
        return str(settings.get("server_info", ""))

    async def _get_handoff_ping(self) -> str:
        settings = await self._get_settings()
        return str(settings.get("handoff_ping", ""))

    async def _get_greeting_snippet(self) -> str:
        settings = await self._get_settings()
        return str(settings.get("greeting_snippet", ""))

    async def _get_routes(self) -> dict:
        doc = await self.coll.find_one({"_id": "routes"})
        return dict(doc.get("items", {})) if doc else {}

    async def _save_routes(self, routes: dict) -> None:
        await self.coll.update_one(
            {"_id": "routes"},
            {"$set": {"items": routes}},
            upsert=True,
        )

    async def _get_learned_items(self) -> list[str]:
        doc = await self.coll.find_one({"_id": "knowledge"})
        return list(doc.get("items", [])) if doc else []

    async def _add_learned_item(self, entry: str) -> int:
        entry = entry.strip()
        items = await self._get_learned_items()
        if entry and entry not in items:
            items.append(entry)
            items = items[-60:]
            await self.coll.update_one(
                {"_id": "knowledge"},
                {"$set": {"items": items}},
                upsert=True,
            )
        return len(items)

    async def _remove_learned_item(self, index_1_based: int):
        items = await self._get_learned_items()
        if index_1_based < 1 or index_1_based > len(items):
            return None
        removed = items.pop(index_1_based - 1)
        await self.coll.update_one(
            {"_id": "knowledge"},
            {"$set": {"items": items}},
            upsert=True,
        )
        return removed

    # -------------------- MODEL DISCOVERY & GROQ CALLS --------------------

    def _discover_groq_model(self) -> str:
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
            settings = await self._get_settings()
            if settings.get("model"):
                return settings["model"]
            if self.env_model:
                return self.env_model
            if self._resolved_model:
                return self._resolved_model

        discovered = await asyncio.to_thread(self._discover_groq_model)
        self._resolved_model = discovered
        return discovered

    def _call_groq(self, model: str, system_msg: str, user_msg: str, json_mode: bool = False) -> str:
        kwargs = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_msg},
                {"role": "user", "content": user_msg},
            ],
            "temperature": 0.2,
            "max_tokens": 500,
        }
        if json_mode:
            kwargs["response_format"] = {"type": "json_object"}
        res = self.client.chat.completions.create(**kwargs)
        return (res.choices[0].message.content or "").strip()

    async def _generate_with_retry(self, system_msg: str, user_msg: str, json_mode: bool = False) -> str:
        model = await self._get_model()
        delays = [3, 8, 15]

        for attempt in range(len(delays) + 1):
            try:
                return await asyncio.to_thread(self._call_groq, model, system_msg, user_msg, json_mode)
            except Exception as exc:
                err = str(exc).lower()
                if ("404" in err or "model_not_found" in err or "does not exist" in err) and attempt == 0:
                    model = await self._get_model(force_refresh=True)
                    self._resolved_model = model
                    await self._update_settings({"model": model})
                    continue
                if ("429" in err or "rate_limit" in err) and attempt < len(delays):
                    await asyncio.sleep(delays[attempt])
                    continue
                raise

    # -------------------- ALIAS, SNIPPET & CATEGORY HELPERS --------------------

    def _lookup_alias_or_snippet(self, name: str) -> tuple[str | None, str | None]:
        """
        Check Modmail's bot.aliases first, then bot.snippets.
        Returns (kind, raw_value) where kind is 'alias', 'snippet', or None.
        """
        if not name:
            return None, None
        key = name.lower().strip().lstrip(self.bot.prefix)

        # 1. Check Modmail aliases (stored in bot.aliases as dict[str, str | list])
        aliases = getattr(self.bot, "aliases", None) or {}
        if key in aliases:
            val = aliases[key]
            if isinstance(val, list):
                val = val[0] if val else ""
            if isinstance(val, str) and val.strip():
                return "alias", val.strip()

        # 2. Check Modmail snippets (stored in bot.snippets)
        snippets = getattr(self.bot, "snippets", None) or {}
        if key in snippets:
            val = snippets[key]
            text = val if isinstance(val, str) else (getattr(val, "content", None) or getattr(val, "text", None))
            if text and str(text).strip():
                return "snippet", str(text).strip()

        return None, None

    def _extract_reply_from_alias(self, alias_cmd: str, thread) -> str:
        """
        Convert a Modmail alias target (e.g. 'areply Hello {recipient}!' or 'reply Hi')
        into clean message text for the user.
        """
        text = alias_cmd.strip().lstrip(self.bot.prefix)
        parts = text.split(None, 1)
        if len(parts) == 2 and parts[0].lower() in (
            "reply", "r", "areply", "ar", "anonreply", "plainreply", "preply", "say"
        ):
            body = parts[1].strip()
        else:
            body = text

        # Support common Modmail template placeholders if present in the alias
        recipient = getattr(thread, "recipient", None)
        if recipient:
            body = (
                body.replace("{recipient}", str(recipient))
                .replace("{recipient.name}", getattr(recipient, "name", str(recipient)))
                .replace("{recipient.mention}", getattr(recipient, "mention", str(recipient)))
            )
        return body

    async def _resolve_action_text(self, name: str, thread) -> tuple[str | None, str | None]:
        """Resolve an alias or snippet name into (kind, message_text)."""
        kind, raw_val = self._lookup_alias_or_snippet(name)
        if kind == "alias" and raw_val:
            return "alias", self._extract_reply_from_alias(raw_val, thread)
        if kind == "snippet" and raw_val:
            return "snippet", raw_val
        return None, None

    def _find_category(self, guild: discord.Guild, raw_cat) -> discord.CategoryChannel | None:
        if not raw_cat or not guild:
            return None
        raw_str = str(raw_cat).strip()
        digits = "".join(ch for ch in raw_str if ch.isdigit())
        if digits:
            ch = guild.get_channel(int(digits))
            if isinstance(ch, discord.CategoryChannel):
                return ch
        for cat in guild.categories:
            if cat.name.lower() == raw_str.lower():
                return cat
        return None

    async def _move_thread_to_category(self, thread, category_id: int) -> str | None:
        if not category_id:
            return None
        guild = thread.channel.guild
        target_cat = guild.get_channel(int(category_id))
        if isinstance(target_cat, discord.CategoryChannel) and thread.channel.category_id != target_cat.id:
            await thread.channel.edit(category=target_cat, reason="AI Ticket Workflow Routing")
            return target_cat.name
        return None

    async def _read_channel_transcript(self, channel, limit: int = 20) -> list[str]:
        lines = []
        try:
            async for msg in channel.history(limit=limit, oldest_first=False):
                if msg.embeds:
                    emb = msg.embeds[0]
                    title = (emb.title or "").strip()
                    author = emb.author.name if emb.author and emb.author.name else title or "Message"
                    desc = (emb.description or "").strip()
                    if desc:
                        lines.append(f"{author}: {desc}")
                elif msg.content and not msg.content.startswith(self.bot.prefix):
                    lines.append(f"{msg.author.display_name}: {msg.content.strip()}")
        except Exception:
            pass
        lines.reverse()
        return lines

    async def _extract_and_save_from_channel(self, channel) -> str | None:
        if not self.client:
            return None
        lines = await self._read_channel_transcript(channel, limit=25)
        if len(lines) < 2:
            return None

        transcript = "\n".join(lines[-20:])
        extracted = await self._generate_with_retry(
            LEARN_EXTRACTOR_PROMPT,
            f"Ticket Transcript:\n{transcript}",
            json_mode=False,
        )
        cleaned = extracted.strip().lstrip("-• ").strip()
        if not cleaned or cleaned.upper() == "NONE":
            return None

        await self._add_learned_item(cleaned)
        return cleaned

    # -------------------- AUTO-REPLY & WORKFLOW EXECUTION --------------------

    def _queue_user_message(self, thread, text: str) -> None:
        text = text.strip()
        if not text:
            return

        chan_id = thread.channel.id
        if chan_id in self._mod_active_channels:
            return

        self._pending_messages.setdefault(chan_id, []).append(text)
        existing = self._pending_tasks.get(chan_id)
        if existing and not existing.done():
            existing.cancel()

        self._pending_tasks[chan_id] = asyncio.create_task(self._flush_after_delay(thread))

    def _parse_ai_decision(self, raw_text: str) -> dict:
        try:
            data = json.loads(raw_text)
            if isinstance(data, dict):
                return {
                    "route": str(data.get("route", "none")).lower().strip(),
                    "needs_staff": bool(data.get("needs_staff", False)),
                    "reply": str(data.get("reply", "")).strip(),
                }
        except Exception:
            pass
        return {"route": "none", "needs_staff": False, "reply": raw_text.strip()}

    async def _send_dm_and_log(self, thread, text: str, log_title: str, color: discord.Color, footer: str = None, ping: str = None) -> None:
        trimmed = text[:1900]
        now = datetime.now(timezone.utc)
        mod_color = getattr(self.bot, "mod_color", discord.Color.blurple())

        user_embed = discord.Embed(
            description=trimmed,
            color=mod_color,
            timestamp=now,
        )
        if not self.anonymous_reply and self.bot.user:
            user_embed.set_author(
                name=f"AI Assistant ({self.bot.user.display_name})",
                icon_url=self.bot.user.display_avatar.url,
            )
        else:
            user_embed.set_author(name="AI Assistant")

        await thread.recipient.send(embed=user_embed)

        log_embed = discord.Embed(
            title=log_title,
            description=trimmed,
            color=color,
            timestamp=now,
        )
        if footer:
            log_embed.set_footer(text=footer)

        await thread.channel.send(content=ping, embed=log_embed)

    async def _deliver_reply(self, thread, decision: dict, routes: dict) -> None:
        route_key = decision.get("route", "none")
        route_cfg = routes.get(route_key)
        needs_staff = bool(decision.get("needs_staff", False))
        reply_text = decision.get("reply", "")

        used_action_label = None
        moved_cat_name = None
        ping_text = None

        if route_cfg:
            needs_staff = True
            action_name = (route_cfg.get("snippet") or "").strip()
            kind, resolved_text = await self._resolve_action_text(action_name, thread)
            if resolved_text:
                reply_text = resolved_text
                used_action_label = f"{kind.capitalize()}: `{action_name}`"

            cat_id = route_cfg.get("category_id")
            if cat_id:
                try:
                    moved_cat_name = await self._move_thread_to_category(thread, cat_id)
                except Exception as exc:
                    await thread.channel.send(f"⚠️ Could not move ticket category: `{exc}`")

            self._mod_active_channels.add(thread.channel.id)

            role_id = route_cfg.get("role_id")
            if role_id:
                ping_text = f"<@&{role_id}>"

        if not ping_text and needs_staff:
            default_ping = await self._get_handoff_ping()
            if default_ping:
                ping_text = default_ping

        if not reply_text:
            return

        status_bits = []
        if route_cfg:
            status_bits.append(f"Route: `{route_key}`")
        if used_action_label:
            status_bits.append(used_action_label)
        if moved_cat_name:
            status_bits.append(f"Moved to: `{moved_cat_name}`")

        title = (
            "AI Workflow Triggered (Staff Handoff)"
            if route_cfg
            else ("AI Auto-Reply (Needs Staff)" if needs_staff else "AI Auto-Reply Sent")
        )
        await self._send_dm_and_log(
            thread=thread,
            text=reply_text,
            log_title=title,
            color=discord.Color.orange() if needs_staff else discord.Color.green(),
            footer=" • ".join(status_bits) if status_bits else None,
            ping=ping_text,
        )

    async def _flush_after_delay(self, thread) -> None:
        chan_id = thread.channel.id
        try:
            await asyncio.sleep(self.debounce_seconds)
        except asyncio.CancelledError:
            return

        messages = self._pending_messages.pop(chan_id, [])
        self._pending_tasks.pop(chan_id, None)
        if not messages or chan_id in self._mod_active_channels:
            return
        if not await self._is_enabled() or OpenAI is None or not self.client:
            return

        history_lines = await self._read_channel_transcript(thread.channel, limit=10)
        combined_text = "\n".join(messages)
        if history_lines:
            context_block = "\n".join(history_lines[-6:])
            prompt = (
                f"User: {thread.recipient}\n"
                f"Recent Ticket History:\n{context_block}\n\n"
                f"Latest User Message:\n{combined_text}"
            )
        else:
            prompt = f"User: {thread.recipient}\nUser Message:\n{combined_text}"

        server_info = await self._get_server_info()
        learned_items = await self._get_learned_items()
        routes = await self._get_routes()
        was_greeted = chan_id in self._greeted_channels
        self._greeted_channels.discard(chan_id)

        system_prompt = build_system_prompt(server_info, learned_items, routes, greeting_sent=was_greeted)

        try:
            async with thread.channel.typing():
                raw_reply = await self._generate_with_retry(system_prompt, prompt, json_mode=True)
        except Exception as exc:
            await thread.channel.send(f"⚠️ Groq auto-reply failed: `{exc}`")
            return

        decision = self._parse_ai_decision(raw_reply)
        try:
            await self._deliver_reply(thread, decision, routes)
        except Exception as exc:
            await thread.channel.send(f"⚠️ Could not DM user AI reply: `{exc}`")

    # -------------------- STAFF COMMANDS --------------------

    @commands.group(name="aiticket", aliases=["ai"], invoke_without_command=True)
    @commands.has_permissions(manage_messages=True)
    async def aiticket(self, ctx):
        """Show AI status and all Discord configuration commands."""
        enabled = await self._is_enabled()
        autolearn = await self._is_autolearn_enabled()
        learned = await self._get_learned_items()
        routes = await self._get_routes()
        info = await self._get_server_info()
        greeting = await self._get_greeting_snippet()
        current_model = await self._get_model() if self.client else "N/A"
        p = ctx.prefix
        await ctx.send(
            f"**AI Auto-Responder:** `{'ON' if enabled else 'OFF'}` | "
            f"**Auto-Learn:** `{'ON' if autolearn else 'OFF'}` | "
            f"**Model:** `{current_model}`\n"
            f"**Greeting Alias/Snippet:** `{greeting if greeting else 'None'}` | "
            f"**Server Info:** `{'Set' if info else 'Not set'}` | "
            f"**Learned Facts:** `{len(learned)}` | **Routes:** `{len(routes)}`\n\n"
            f"**Setup & Training Commands:**\n"
            f"• `{p}aiticket toggle` / `on` / `off` — Turn AI auto-replies on or off\n"
            f"• `{p}aiticket teach <plain English rule, FAQ, or workflow>` — Teach facts OR alias/snippet actions!\n"
            f"• `{p}aiticket greeting <alias_or_snippet|none>` — Set or clear the welcome greeting alias/snippet\n"
            f"• `{p}aiticket info <text>` — Set server/game overview & rules\n"
            f"• `{p}aiticket learn` — Extract & save the Q&A from this ticket\n"
            f"• `{p}aiticket memory` / `forget <#>` — View or delete learned facts\n"
            f"• `{p}aiticket routes` / `route remove <name>` — View or delete workflow routes"
        )

    @aiticket.command(name="teach")
    @commands.has_permissions(manage_messages=True)
    async def aiticket_teach(self, ctx, *, instruction: str):
        """Teach the AI a fact, a welcome greeting alias/snippet, or a route in plain English!"""
        if not self.client:
            count = await self._add_learned_item(instruction)
            await ctx.send(f"✅ Saved to AI memory (total learned items: **{count}**):\n> {instruction}")
            return

        async with ctx.typing():
            try:
                raw = await self._generate_with_retry(TEACH_PARSER_PROMPT, instruction, json_mode=True)
                parsed = json.loads(raw)
            except Exception:
                parsed = {"type": "fact", "fact": instruction.strip()}

        kind = str(parsed.get("type", "fact")).lower().strip()

        # 1. Greeting workflow (supports both Modmail aliases and snippets)
        if kind == "greeting":
            name = str(parsed.get("snippet") or "").lower().strip().lstrip(ctx.prefix)
            if not name:
                await ctx.send(
                    f"ℹ️ Which alias or snippet should I use for greetings? Tell me like:\n"
                    f"`{ctx.prefix}aiticket teach use the -greeting alias when a new ticket opens`"
                )
                return
            found_kind, _ = self._lookup_alias_or_snippet(name)
            await self._update_settings({"greeting_snippet": name})
            status = (
                f"found as Modmail **{found_kind}** and active!"
                if found_kind
                else "warning: not found in aliases or snippets yet—double-check `-alias` or `-snippet`."
            )
            await ctx.send(f"✅ **Learned New-Ticket Greeting!** I will now use **`{name}`** whenever a new ticket opens ({status})")
            return

        # 2. Alias/Snippet + Category routing workflow
        if kind == "route":
            key = str(parsed.get("name") or "custom").lower().strip().replace(" ", "_")
            raw_snip = parsed.get("snippet")
            snip_val = str(raw_snip).lower().strip().lstrip(ctx.prefix) if raw_snip else None
            if snip_val in ("", "none", "null"):
                snip_val = None

            cat_obj = self._find_category(ctx.guild, parsed.get("category_id"))
            cat_val = cat_obj.id if cat_obj else None

            raw_role = str(parsed.get("role_id") or "")
            role_digits = "".join(ch for ch in raw_role if ch.isdigit())
            role_val = int(role_digits) if role_digits else None

            desc = str(parsed.get("description") or instruction).strip()

            routes = await self._get_routes()
            routes[key] = {
                "snippet": snip_val,
                "category_id": cat_val,
                "role_id": role_val,
                "description": desc,
            }
            await self._save_routes(routes)

            found_kind, _ = self._lookup_alias_or_snippet(snip_val) if snip_val else (None, None)
            snip_note = (
                f"`{snip_val}` ({f'found {found_kind}' if found_kind else 'warning: alias/snippet not found yet'})"
                if snip_val
                else "`None`"
            )
            cat_note = f"`{cat_obj.name}` (`{cat_val}`)" if cat_obj else "`None`"
            await ctx.send(
                f"✅ **Learned Workflow Route (`{key}`):**\n"
                f"• **When:** {desc}\n"
                f"• **Alias / Snippet:** {snip_note}\n"
                f"• **Move to Category:** {cat_note}\n"
                f"• **Staff Ping:** {f'<@&{role_val}>' if role_val else '`None`'}"
            )
            return

        # 3. Standard knowledge/rule fact
        fact_text = str(parsed.get("fact") or instruction).strip()
        count = await self._add_learned_item(fact_text)
        await ctx.send(f"✅ Saved to AI memory (total learned items: **{count}**):\n> {fact_text}")

    @aiticket.command(name="greeting")
    @commands.has_permissions(manage_messages=True)
    async def aiticket_greeting(self, ctx, name: str = None):
        """Set a Modmail alias or snippet to send when a new ticket opens (or 'none')."""
        if not name:
            current = await self._get_greeting_snippet()
            await ctx.send(f"Current auto-greeting alias/snippet: `{current if current else 'None'}`")
            return
        if name.lower() in ("none", "off", "clear"):
            await self._update_settings({"greeting_snippet": ""})
            await ctx.send("Cleared automatic new-ticket greeting.")
            return
        clean = name.lower().strip().lstrip(ctx.prefix)
        found_kind, _ = self._lookup_alias_or_snippet(clean)
        await self._update_settings({"greeting_snippet": clean})
        status = (
            f"found as Modmail **{found_kind}** and ready!"
            if found_kind
            else "warning: not found in aliases or snippets yet."
        )
        await ctx.send(f"✅ New-ticket auto-greeting set to **`{clean}`** ({status})")

    @aiticket.command(name="toggle")
    @commands.has_permissions(manage_messages=True)
    async def aiticket_toggle(self, ctx):
        new_state = not await self._is_enabled()
        await self._update_settings({"enabled": new_state})
        await ctx.send(f"AI Auto-Responder is now **{'ON' if new_state else 'OFF'}**.")

    @aiticket.command(name="on", aliases=["enable"])
    @commands.has_permissions(manage_messages=True)
    async def aiticket_on(self, ctx):
        await self._update_settings({"enabled": True})
        await ctx.send("AI Auto-Responder is now **ON**.")

    @aiticket.command(name="off", aliases=["disable"])
    @commands.has_permissions(manage_messages=True)
    async def aiticket_off(self, ctx):
        await self._update_settings({"enabled": False})
        await ctx.send("AI Auto-Responder is now **OFF**.")

    @aiticket.command(name="info")
    @commands.has_permissions(manage_messages=True)
    async def aiticket_info(self, ctx, *, text: str = None):
        if not text:
            current = await self._get_server_info()
            if not current:
                await ctx.send(f"No server info set yet. Run `{ctx.prefix}aiticket info <your server/game info and rules>`.")
            else:
                await ctx.send(f"**Current Server & Rules Info:**\n{current[:1900]}")
            return
        await self._update_settings({"server_info": text.strip()})
        await ctx.send("✅ Updated base server/game info & rules in database!")

    @aiticket.command(name="ping")
    @commands.has_permissions(manage_messages=True)
    async def aiticket_ping(self, ctx, role_id: str = None):
        if not role_id:
            current = await self._get_handoff_ping()
            await ctx.send(f"Default staff escalation ping: {current if current else '`None`'}")
            return
        if role_id.lower() in ("none", "off", "clear"):
            await self._update_settings({"handoff_ping": ""})
            await ctx.send("Cleared default staff escalation ping.")
            return
        clean_id = "".join(ch for ch in role_id if ch.isdigit())
        if not clean_id:
            await ctx.send("Please provide a valid Role ID (or `none`).")
            return
        ping_str = f"<@&{clean_id}>"
        await self._update_settings({"handoff_ping": ping_str})
        await ctx.send(f"✅ Default staff escalation ping set to {ping_str}.")

    @aiticket.group(name="route", aliases=["routes"], invoke_without_command=True)
    @commands.has_permissions(manage_messages=True)
    async def aiticket_route(self, ctx):
        routes = await self._get_routes()
        if not routes:
            p = ctx.prefix
            await ctx.send(
                "No workflow routes set yet.\n"
                f"Teach one in plain English with:\n`{p}aiticket teach when someone wants to appeal, send the -appeal alias and move the ticket to Appeals`"
            )
            return
        lines = []
        for name, cfg in routes.items():
            snip = cfg.get("snippet") or "None"
            found_kind, _ = self._lookup_alias_or_snippet(snip) if snip != "None" else (None, None)
            snip_status = f"OK ({found_kind})" if found_kind else ("N/A" if snip == "None" else "Not found")
            cat_id = cfg.get("category_id")
            cat_obj = ctx.guild.get_channel(int(cat_id)) if cat_id else None
            cat_str = f"`{cat_obj.name}`" if cat_obj else (f"`{cat_id}` (missing)" if cat_id else "None")
            role_id = cfg.get("role_id")
            role_str = f"<@&{role_id}>" if role_id else "None"
            desc = cfg.get("description", "")
            lines.append(
                f"• **{name}** — Alias/Snippet: `{snip}` ({snip_status}) | Category: {cat_str} | Ping: {role_str}\n"
                f"  *Trigger:* {desc}"
            )
        await ctx.send("**Configured AI Workflow Routes:**\n" + "\n".join(lines)[:1900])

    @aiticket_route.command(name="remove", aliases=["delete", "del"])
    @commands.has_permissions(manage_messages=True)
    async def aiticket_route_remove(self, ctx, name: str):
        key = name.lower().strip()
        routes = await self._get_routes()
        if key not in routes:
            await ctx.send(f"Route `{key}` not found. Check `{ctx.prefix}aiticket routes`.")
            return
        del routes[key]
        await self._save_routes(routes)
        await ctx.send(f"🗑️ Removed workflow route **`{key}`**.")

    @aiticket.command(name="learn")
    @commands.has_permissions(manage_messages=True)
    async def aiticket_learn(self, ctx):
        if not self.client:
            await ctx.send("⚠️ `GROQ_API_KEY` is not configured.")
            return
        async with ctx.typing():
            try:
                learned = await self._extract_and_save_from_channel(ctx.channel)
            except Exception as exc:
                await ctx.send(f"⚠️ Failed to learn from this ticket: `{exc}`")
                return

        if not learned:
            await ctx.send(
                "ℹ️ Nothing reusable found to save. "
                f"You can still teach it manually with `{ctx.prefix}aiticket teach <info>`."
            )
            return

        await ctx.send(f"🧠 Learned from this ticket and saved:\n> {learned}")

    @aiticket.command(name="autolearn")
    @commands.has_permissions(manage_messages=True)
    async def aiticket_autolearn(self, ctx):
        new_state = not await self._is_autolearn_enabled()
        await self._update_settings({"autolearn": new_state})
        await ctx.send(f"Auto-Learn on ticket close is now **{'ON' if new_state else 'OFF'}**.")

    @aiticket.command(name="memory", aliases=["list"])
    @commands.has_permissions(manage_messages=True)
    async def aiticket_memory(self, ctx):
        items = await self._get_learned_items()
        if not items:
            await ctx.send(f"AI memory is empty. Use `{ctx.prefix}aiticket teach <info>` to add facts!")
            return
        lines = [f"**{i}.** {item}" for i, item in enumerate(items, start=1)]
        text = "\n".join(lines)
        await ctx.send(f"**Learned Knowledge ({len(items)}):**\n{text[:1900]}")

    @aiticket.command(name="forget", aliases=["delete", "remove"])
    @commands.has_permissions(manage_messages=True)
    async def aiticket_forget(self, ctx, index: int):
        removed = await self._remove_learned_item(index)
        if not removed:
            await ctx.send(f"Invalid number. Check `{ctx.prefix}aiticket memory` first.")
            return
        await ctx.send(f"🗑️ Removed item **#{index}**:\n> {removed}")

    @aiticket.command(name="model")
    @commands.has_permissions(manage_messages=True)
    async def aiticket_model(self, ctx, model_name: str = None):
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
            self._resolved_model = None
            discovered = await self._get_model(force_refresh=True)
            await ctx.send(f"Groq model reset to auto-detect (`{discovered}`).")
            return
        self._resolved_model = model_name
        await self._update_settings({"model": model_name})
        await ctx.send(f"Groq model updated to `{model_name}`.")

    # -------------------- MODMAIL EVENTS --------------------

    @commands.Cog.listener()
    async def on_thread_ready(self, thread, creator, category, initial_message):
        if await self._is_enabled():
            greeting_name = await self._get_greeting_snippet()
            if greeting_name:
                kind, resolved_text = await self._resolve_action_text(greeting_name, thread)
                if resolved_text:
                    try:
                        await self._send_dm_and_log(
                            thread=thread,
                            text=resolved_text,
                            log_title=f"AI Auto-Greeting ({kind}: `{greeting_name}`)",
                            color=discord.Color.blurple(),
                        )
                        self._greeted_channels.add(thread.channel.id)
                    except Exception as exc:
                        await thread.channel.send(f"⚠️ Could not send auto-greeting: `{exc}`")

        if initial_message:
            self._queue_user_message(thread, initial_message.content or "")

    @commands.Cog.listener()
    async def on_thread_reply(self, thread, from_mod, message, anonymous, plain):
        if from_mod:
            self._mod_active_channels.add(thread.channel.id)
            return
        if message:
            self._queue_user_message(thread, message.content or "")

    @commands.Cog.listener()
    async def on_thread_close(self, thread, closer, silent, delete_channel, message, scheduled):
        chan_id = thread.channel.id
        had_mod_reply = chan_id in self._mod_active_channels
        self._mod_active_channels.discard(chan_id)
        self._greeted_channels.discard(chan_id)

        if not had_mod_reply or not await self._is_autolearn_enabled():
            return
        try:
            await self._extract_and_save_from_channel(thread.channel)
        except Exception:
            pass


async def setup(bot):
    await bot.add_cog(AITickets(bot))
