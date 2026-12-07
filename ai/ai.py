import os
import re
import sys
import copy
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


TEACH_PARSER_PROMPT = """You are a configuration parser for a Discord Modmail support plugin.
A staff member gave a `-aiticket teach` instruction in natural language.
Extract ALL configuration actions implied by their message and return VALID JSON ONLY in this exact structure:

{
  "greeting": {
    "set": false,
    "snippet": null,
    "rule": null
  },
  "routes": [
    {
      "name": "short_snake_case_key",
      "snippets": ["alias_or_snippet_name_1", "alias_or_snippet_name_2"],
      "category": "category_name_or_id_or_null",
      "role_id": "digits_or_null",
      "handoff": true,
      "description": "Clear description of when this route should trigger"
    }
  ],
  "facts": [
    "Clean, self-contained rule, FAQ, answer, or behavior/tone guideline"
  ]
}

Guidelines:
- Be flexible with phrasing. Staff may write casually, use slang, typos, or combine multiple ideas in one message.
- If they mention greeting/welcoming new tickets or a greeting alias/snippet (like `-greeting` or `greeting`), set `greeting.set = true`, extract `snippet` (without leading `-` or prefix) if named, and put any extra greeting behavior (like when to greet or how to follow up) in `greeting.rule`.
- If they describe what to do when a user wants a specific thing (appeals, reports, roles, events, bugs, partnerships, etc.) involving one or MORE aliases/snippets, a category, or a role ping, add an entry to `routes`.
- Put ALL mentioned aliases or snippets in `snippets` in the exact order they should run (without leading `-` or prefix, e.g. `["exec", "appeal"]`). Use `[]` if none were mentioned.
- Set `handoff = false` only if they explicitly say the bot should keep handling/answering afterward; otherwise `true`.
- Put any factual info, server/game rules, FAQs, links, or tone/personality instructions into `facts`. A single message can populate multiple fields (e.g. both a `route` and a `fact`).
- Never invent IDs or names that weren't mentioned or strongly implied; use `null` or `[]` when not applicable.
"""


LEARN_EXTRACTOR_PROMPT = """You extract reusable support knowledge from resolved Discord Modmail tickets.
Read the ticket transcript below and determine if a staff member provided a clear, reusable answer, rule clarification, or fix that would help future members with the same question.

Rules:
- If the ticket is private/one-off (a specific user's ban appeal, a report against a specific player, personal drama, or unresolved), output ONLY: NONE
- Otherwise, output ONE concise, self-contained bullet point (1-2 sentences max) stating the question/issue and the official answer/solution. Do not include usernames or private details."""


def build_system_prompt(
    server_info: str,
    learned_items: list[str],
    routes: dict,
    greeting_sent: bool = False,
    greeting_rule: str = "",
) -> str:
    base_section = server_info.strip() if server_info.strip() else "No server overview set yet."
    learned_section = (
        "\n".join(f"- {item}" for item in learned_items[-50:])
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

    if greeting_sent:
        extra_rule = f" Custom greeting instruction: {greeting_rule.strip()}" if greeting_rule.strip() else ""
        greeting_note = (
            "- An automatic welcome greeting was ALREADY just sent to the user. "
            "If the user ONLY sent a casual greeting/filler (like 'hi', 'hello', 'yo', 'hey', 'sup', or 'help') without a specific question or request, "
            f'set "reply" to "" (empty string) so we do not double-greet them. Otherwise, answer their question or handle their request directly.{extra_rule}'
        )
    else:
        greeting_note = (
            f"- Greeting behavior note: {greeting_rule.strip()}"
            if greeting_rule.strip()
            else ""
        )

    return f"""You are a friendly, natural-sounding member of the Support Team for this Discord server/group.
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
1. Write naturally like a real, helpful human support team member—warm, relaxed, and conversational, never robotic. Follow any tone/style/formatting instructions in Learned Knowledge.
2. Rely ONLY on the Server Info, Learned Knowledge, and current ticket conversation for facts.
3. NEVER guess or invent game mechanics, dates, ranks, perks, refunds, or rule outcomes.
4. When mentioning a channel by ID, output ONLY `<#channel_id>` (never `#name (<#channel_id>)`).
5. If the question is NOT answered below or requires senior staff/moderator action (such as ban/mute appeals, player reports, role/rank changes, or account issues), set "needs_staff": true and let them know naturally that someone from the team will look into it shortly (optionally asking 1-2 quick clarifying questions if helpful).
6. Keep "reply" clear and concise.
{greeting_note}

SERVER & RULES INFO:
{base_section}

LEARNED KNOWLEDGE & STYLE NOTES:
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

        self.debounce_seconds = 5.0
        self._pending_tasks = {}
        self._pending_messages = {}
        self._mod_active_channels = set()
        self._greeted_channels = set()

    # -------------------- CORE PERMISSIONS CHECK --------------------

    async def _has_bot_permission(self, ctx) -> bool:
        if await self.bot.is_owner(ctx.author):
            return True

        perms = getattr(ctx.author, "guild_permissions", None) or getattr(ctx.author, "resolved_permissions", None)
        if perms and perms.administrator:
            return True

        for attr_name in ("permission_check", "check_permissions", "has_permission", "get_permissions"):
            fn = getattr(self.bot, attr_name, None)
            if callable(fn):
                for call_args in ((ctx,), (ctx.author, ctx.command), (ctx.author,)):
                    try:
                        res = fn(*call_args)
                        if asyncio.iscoroutine(res):
                            res = await res
                        if res is True:
                            return True
                        if isinstance(res, (int, float)) and res > 0:
                            return True
                    except TypeError:
                        continue
                    except Exception:
                        break

        cmd = ctx.command
        while cmd is not None:
            for check in getattr(cmd, "checks", ()):
                if getattr(check, "__self__", None) is self:
                    continue
                try:
                    res = check(ctx)
                    if asyncio.iscoroutine(res):
                        res = await res
                    if res:
                        return True
                except Exception:
                    pass
            cmd = getattr(cmd, "parent", None)

        author_roles = {r.id for r in getattr(ctx.author, "roles", [])}
        for role_attr in ("mod_roles", "admin_roles", "level_permissions"):
            val = getattr(self.bot, role_attr, None)
            if isinstance(val, dict):
                for level, targets in val.items():
                    if str(level).lower() in ("admin", "administrator", "owner", "moderator", "mod", "3", "4"):
                        if isinstance(targets, (set, list, tuple)) and author_roles.intersection(targets):
                            return True
            elif isinstance(val, (set, list, tuple)) and author_roles.intersection(val):
                return True

        return False

    async def cog_check(self, ctx) -> bool:
        if ctx.cog is self:
            return await self._has_bot_permission(ctx)
        return True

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

    async def _get_greeting_rule(self) -> str:
        settings = await self._get_settings()
        return str(settings.get("greeting_rule", ""))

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
            items = items[-75:]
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
            "temperature": 0.35,
            "max_tokens": 550,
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

    def _clean_reply_text(self, text: str) -> str:
        text = re.sub(
            r"(?:the\s+)?#[\w-]+\s*(?:channel\s*)?\(\s*(<#\d+>)\s*\)",
            r"\1",
            text,
            flags=re.IGNORECASE,
        )
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text.strip()

    def _get_route_snippets(self, route_cfg: dict) -> list[str]:
        if not isinstance(route_cfg, dict):
            return []
        raw_list = route_cfg.get("snippets")
        if isinstance(raw_list, list) and raw_list:
            return [str(x).lower().strip().lstrip(self.bot.prefix) for x in raw_list if x and str(x).strip()]
        single = route_cfg.get("snippet")
        if single and str(single).strip():
            return [str(single).lower().strip().lstrip(self.bot.prefix)]
        return []

    def _lookup_alias_or_snippet(self, name: str) -> tuple[str | None, str | None]:
        if not name:
            return None, None
        key = name.lower().strip().lstrip(self.bot.prefix)

        aliases = getattr(self.bot, "aliases", None) or {}
        if key in aliases:
            val = aliases[key]
            if isinstance(val, list):
                val = " && ".join(str(v) for v in val if v)
            if isinstance(val, str) and val.strip():
                return "alias", val.strip()

        snippets = getattr(self.bot, "snippets", None) or {}
        if key in snippets:
            val = snippets[key]
            text = val if isinstance(val, str) else (getattr(val, "content", None) or getattr(val, "text", None))
            if text and str(text).strip():
                return "snippet", str(text).strip()

        return None, None

    def _substitute_thread_vars(self, text: str, thread) -> str:
        recipient = getattr(thread, "recipient", None)
        if recipient:
            text = (
                text.replace("{recipient}", str(recipient))
                .replace("{recipient.name}", getattr(recipient, "name", str(recipient)))
                .replace("{recipient.mention}", getattr(recipient, "mention", str(recipient)))
                .replace("{recipient.id}", str(getattr(recipient, "id", "")))
            )
        return text

    def _parse_alias_command(self, alias_cmd: str, thread) -> tuple[bool, str]:
        """Return (is_dm_reply, text_or_command)."""
        text = alias_cmd.strip()
        if len(text) >= 2 and text[0] == text[-1] and text[0] in ('"', "'"):
            text = text[1:-1].strip()

        stripped = text.lstrip(self.bot.prefix).strip()
        reply_cmds = {
            "reply", "r",
            "areply", "ar", "anonreply",
            "freply", "fr",
            "fareply", "far", "afreply", "afr",
            "plainreply", "preply",
            "say",
        }
        parts = stripped.split(None, 1)
        if len(parts) == 2 and parts[0].lower() in reply_cmds:
            body = parts[1].strip()
            if len(body) >= 2 and body[0] == body[-1] and body[0] in ('"', "'"):
                body = body[1:-1].strip()
            return True, self._substitute_thread_vars(body, thread)

        cmd_line = self._substitute_thread_vars(stripped, thread)
        return False, f"{self.bot.prefix}{cmd_line}"

    async def _invoke_modmail_command(self, thread, full_command: str) -> bool:
        """Execute a Modmail command/alias natively inside the ticket channel."""
        channel = thread.channel
        guild = getattr(channel, "guild", None)
        invoker = getattr(guild, "owner", None) or self.bot.user

        ref_msg = None
        try:
            async for m in channel.history(limit=5):
                ref_msg = m
                break
        except Exception:
            pass

        if ref_msg is None:
            return False

        try:
            fake_msg = copy.copy(ref_msg)
            fake_msg.content = full_command
            fake_msg.author = invoker
            await self.bot.process_commands(fake_msg)
            return True
        except Exception as exc:
            await channel.send(f"⚠️ Could not run command `{full_command}`: `{exc}`")
            return False

    async def _resolve_action_text(self, name: str, thread) -> tuple[str | None, str | None]:
        kind, raw_val = self._lookup_alias_or_snippet(name)
        if kind == "alias" and raw_val:
            is_reply, parsed = self._parse_alias_command(raw_val, thread)
            if is_reply:
                return "alias", parsed
            return "command", parsed
        if kind == "snippet" and raw_val:
            return "snippet", self._substitute_thread_vars(raw_val, thread)
        return None, None

    def _find_category(self, guild: discord.Guild, raw_cat) -> discord.CategoryChannel | None:
        if not raw_cat or not guild:
            return None
        raw_str = str(raw_cat).strip()
        if not raw_str or raw_str.lower() in ("none", "null"):
            return None
        digits = "".join(ch for ch in raw_str if ch.isdigit())
        if digits:
            ch = guild.get_channel(int(digits))
            if isinstance(ch, discord.CategoryChannel):
                return ch
        for cat in guild.categories:
            if cat.name.lower() == raw_str.lower():
                return cat
        for cat in guild.categories:
            if raw_str.lower() in cat.name.lower():
                return cat
        return None

    async def _move_thread_to_category(self, thread, category_id: int) -> str | None:
        if not category_id:
            return None
        guild = thread.channel.guild
        target_cat = guild.get_channel(int(category_id))
        if isinstance(target_cat, discord.CategoryChannel) and thread.channel.category_id != target_cat.id:
            await thread.channel.edit(category=target_cat, reason="Ticket Workflow Routing")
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

    async def _append_modmail_log(self, thread, message_id: int, content: str, author=None) -> None:
        """Record AI replies in Modmail's Logviewer as 'AUTO' while keeping user DMs as 'Support Team'."""
        base_author = author or getattr(thread.channel.guild, "me", None) or self.bot.user
        now_iso = datetime.now(timezone.utc).isoformat()

        class _AutoLogAuthor:
            def __init__(self, ref):
                self.id = getattr(ref, "id", 0)
                self.name = "AUTO"
                self.display_name = "AUTO"
                self.discriminator = getattr(ref, "discriminator", "0000")
                self.display_avatar = getattr(ref, "display_avatar", None)
                self.avatar_url = str(getattr(self.display_avatar, "url", "")) if self.display_avatar else ""
                self.bot = True

        auto_author = _AutoLogAuthor(base_author)

        # 1. Try native thread logging helpers if present on this Modmail fork
        for method_name in ("append_log", "log_message", "add_log"):
            fn = getattr(thread, method_name, None)
            if callable(fn):
                try:
                    res = fn(content, author=auto_author, message_id=message_id)
                    if asyncio.iscoroutine(res):
                        await res
                    return
                except TypeError:
                    try:
                        res = fn(content)
                        if asyncio.iscoroutine(res):
                            await res
                        return
                    except Exception:
                        pass
                except Exception:
                    pass

        # 2. Fallback: write directly to Modmail's logs collection in kyb3r/modmail schema
        api_logs = getattr(getattr(self.bot, "api", None), "logs", None)
        db_logs = getattr(getattr(self.bot, "db", None), "logs", None)
        logs_coll = api_logs if api_logs is not None else db_logs
        thread_id = getattr(thread, "id", None) or getattr(thread, "_id", None)
        if logs_coll is not None and thread_id is not None:
            log_entry = {
                "timestamp": now_iso,
                "message_id": str(message_id),
                "author": {
                    "id": str(auto_author.id),
                    "name": "AUTO",
                    "discriminator": auto_author.discriminator,
                    "avatar_url": auto_author.avatar_url,
                    "mod": True,
                },
                "content": content,
                "type": "thread_message",
                "attachments": [],
            }
            try:
                await logs_coll.update_one(
                    {"_id": str(thread_id)},
                    {"$push": {"messages": log_entry}},
                )
            except Exception:
                pass

    async def _send_dm_and_log(self, thread, text: str, log_title: str, color: discord.Color, footer: str = None, ping: str = None) -> None:
        # Move any <@&role_id> out of DM text so users never see "@unknown-role"
        role_mentions = re.findall(r"<@&\d+>", text)
        clean_dm_text = re.sub(r"\n?\s*<@&\d+>\s*\n?", "\n", text)
        trimmed = self._clean_reply_text(clean_dm_text)[:1900]

        extra_pings = " ".join(dict.fromkeys(role_mentions))
        combined_ping = " ".join(p for p in (ping, extra_pings) if p).strip() or None

        if not trimmed:
            if combined_ping:
                await thread.channel.send(content=combined_ping)
            return

        now = datetime.now(timezone.utc)
        mod_color = getattr(self.bot, "mod_color", discord.Color.blurple())
        guild_icon = (
            thread.channel.guild.icon.url
            if getattr(thread.channel, "guild", None) and thread.channel.guild.icon
            else None
        )

        user_embed = discord.Embed(
            description=trimmed,
            color=mod_color,
            timestamp=now,
        )
        if guild_icon:
            user_embed.set_author(name="Support Team", icon_url=guild_icon)
        else:
            user_embed.set_author(name="Support Team")

        dm_msg = await thread.recipient.send(embed=user_embed)

        log_embed = discord.Embed(
            title=log_title,
            description=trimmed,
            color=color,
            timestamp=now,
        )
        if footer:
            log_embed.set_footer(text=footer)

        chan_msg = await thread.channel.send(content=combined_ping, embed=log_embed)
        await self._append_modmail_log(thread, getattr(chan_msg, "id", dm_msg.id), trimmed)

    async def _deliver_reply(self, thread, decision: dict, routes: dict) -> None:
        route_key = decision.get("route", "none")
        route_cfg = routes.get(route_key)
        needs_staff = bool(decision.get("needs_staff", False))
        reply_text = decision.get("reply", "")
        reply_messages = [reply_text] if reply_text else []

        used_actions = []
        moved_cat_name = None
        ping_text = None

        if route_cfg:
            should_handoff = bool(route_cfg.get("handoff", True))
            if should_handoff:
                needs_staff = True

            action_names = self._get_route_snippets(route_cfg)
            dm_replies = []

            for action_name in action_names:
                kind, raw_val = self._lookup_alias_or_snippet(action_name)
                if kind == "alias" and raw_val:
                    sub_parts = [p.strip() for p in raw_val.split("&&") if p.strip()]
                    for sub in sub_parts:
                        is_reply, parsed = self._parse_alias_command(sub, thread)
                        if is_reply and parsed:
                            dm_replies.append(parsed)
                        elif not is_reply and parsed:
                            await self._invoke_modmail_command(thread, parsed)
                    used_actions.append(f"Alias: `{action_name}`")
                elif kind == "snippet" and raw_val:
                    dm_replies.append(self._substitute_thread_vars(raw_val, thread))
                    used_actions.append(f"Snippet: `{action_name}`")
                else:
                    cmd_obj = self.bot.get_command(action_name)
                    if cmd_obj is not None:
                        await self._invoke_modmail_command(thread, f"{self.bot.prefix}{action_name}")
                        used_actions.append(f"Cmd: `{action_name}`")

            if dm_replies:
                reply_messages = dm_replies
            elif action_names and used_actions:
                reply_messages = []

            cat_id = route_cfg.get("category_id")
            if cat_id:
                try:
                    moved_cat_name = await self._move_thread_to_category(thread, cat_id)
                except Exception as exc:
                    await thread.channel.send(f"⚠️ Could not move ticket category: `{exc}`")

            if should_handoff:
                self._mod_active_channels.add(thread.channel.id)

            role_id = route_cfg.get("role_id")
            if role_id:
                ping_text = f"<@&{role_id}>"

        if not ping_text and needs_staff:
            default_ping = await self._get_handoff_ping()
            if default_ping:
                ping_text = default_ping

        if not reply_messages:
            if ping_text or moved_cat_name or used_actions:
                status_bits = []
                if route_cfg:
                    status_bits.append(f"Route: `{route_key}`")
                status_bits.extend(used_actions)
                if moved_cat_name:
                    status_bits.append(f"Moved to: `{moved_cat_name}`")
                await thread.channel.send(content=ping_text, embed=discord.Embed(
                    title="Workflow Route Executed",
                    description=" • ".join(status_bits),
                    color=discord.Color.orange(),
                    timestamp=datetime.now(timezone.utc),
                ))
            return

        status_bits = []
        if route_cfg:
            status_bits.append(f"Route: `{route_key}`")
        status_bits.extend(used_actions)
        if moved_cat_name:
            status_bits.append(f"Moved to: `{moved_cat_name}`")

        title = (
            "Support Team Auto-Reply (Staff Handoff)"
            if (route_cfg and route_cfg.get("handoff", True))
            else ("Support Team Auto-Reply (Routed)" if route_cfg else ("Support Team Auto-Reply (Needs Staff)" if needs_staff else "Support Team Auto-Reply Sent"))
        )
        for idx, msg_text in enumerate(reply_messages):
            await self._send_dm_and_log(
                thread=thread,
                text=msg_text,
                log_title=title,
                color=discord.Color.orange() if needs_staff else discord.Color.green(),
                footer=(" • ".join(status_bits) if status_bits else None) if idx == 0 else None,
                ping=ping_text if idx == 0 else None,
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
        greeting_rule = await self._get_greeting_rule()
        was_greeted = chan_id in self._greeted_channels
        self._greeted_channels.discard(chan_id)

        system_prompt = build_system_prompt(
            server_info,
            learned_items,
            routes,
            greeting_sent=was_greeted,
            greeting_rule=greeting_rule,
        )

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
            f"**Support Auto-Responder:** `{'ON' if enabled else 'OFF'}` | "
            f"**Auto-Learn:** `{'ON' if autolearn else 'OFF'}` | "
            f"**Model:** `{current_model}`\n"
            f"**Greeting Alias/Snippet:** `{greeting if greeting else 'None'}` | "
            f"**Server Info:** `{'Set' if info else 'Not set'}` | "
            f"**Learned Facts:** `{len(learned)}` | **Routes:** `{len(routes)}`\n\n"
            f"**Setup & Training Commands:**\n"
            f"• `{p}aiticket toggle` / `on` / `off` — Turn auto-replies on or off\n"
            f"• `{p}aiticket teach <anything in plain English>` — Teach facts, rules, tone, greetings, or routes\n"
            f"• `{p}aiticket greeting <alias_or_snippet|none>` — Set or clear the welcome greeting alias/snippet\n"
            f"• `{p}aiticket info <text>` — Set server/game overview & rules\n"
            f"• `{p}aiticket learn` — Extract & save the Q&A from this ticket\n"
            f"• `{p}aiticket memory` / `forget <#>` — View or delete learned facts\n"
            f"• `{p}aiticket routes` / `route remove <name>` — View or delete workflow routes"
        )

    @aiticket.command(name="teach")
    async def aiticket_teach(self, ctx, *, instruction: str):
        """Teach facts, rules, tone, greetings, or workflow routes in flexible natural language."""
        if not self.client:
            count = await self._add_learned_item(instruction)
            await ctx.send(f"✅ Saved to memory (total learned items: **{count}**):\n> {instruction}")
            return

        async with ctx.typing():
            try:
                raw = await self._generate_with_retry(TEACH_PARSER_PROMPT, instruction, json_mode=True)
                parsed = json.loads(raw)
                if not isinstance(parsed, dict):
                    parsed = {}
            except Exception:
                parsed = {"facts": [instruction.strip()]}

        summaries = []

        greeting_cfg = parsed.get("greeting")
        if isinstance(greeting_cfg, dict) and greeting_cfg.get("set"):
            updates = {}
            raw_snip = greeting_cfg.get("snippet")
            if raw_snip and str(raw_snip).lower() not in ("none", "null"):
                clean_snip = str(raw_snip).lower().strip().lstrip(ctx.prefix)
                updates["greeting_snippet"] = clean_snip
                found_kind, _ = self._lookup_alias_or_snippet(clean_snip)
                snip_status = f"found {found_kind}" if found_kind else "not found yet"
                summaries.append(f"• **Greeting:** `{clean_snip}` ({snip_status})")

            raw_rule = greeting_cfg.get("rule")
            if raw_rule and str(raw_rule).lower() not in ("none", "null"):
                updates["greeting_rule"] = str(raw_rule).strip()
                summaries.append(f"• **Greeting Rule:** {str(raw_rule).strip()}")

            if updates:
                await self._update_settings(updates)

        raw_routes = parsed.get("routes")
        if isinstance(raw_routes, list) and raw_routes:
            routes = await self._get_routes()
            for r in raw_routes:
                if not isinstance(r, dict):
                    continue
                key = str(r.get("name") or "custom").lower().strip().replace(" ", "_")
                if not key:
                    continue

                snip_list = []
                raw_snips = r.get("snippets")
                if isinstance(raw_snips, list):
                    for s in raw_snips:
                        if s and str(s).lower() not in ("none", "null", ""):
                            snip_list.append(str(s).lower().strip().lstrip(ctx.prefix))
                elif r.get("snippet") and str(r.get("snippet")).lower() not in ("none", "null", ""):
                    snip_list.append(str(r.get("snippet")).lower().strip().lstrip(ctx.prefix))

                cat_obj = self._find_category(ctx.guild, r.get("category"))
                cat_val = cat_obj.id if cat_obj else None

                raw_role = str(r.get("role_id") or "")
                role_digits = "".join(ch for ch in raw_role if ch.isdigit())
                role_val = int(role_digits) if role_digits else None

                handoff_val = bool(r.get("handoff", True))
                desc = str(r.get("description") or instruction).strip()

                routes[key] = {
                    "snippets": snip_list,
                    "category_id": cat_val,
                    "role_id": role_val,
                    "handoff": handoff_val,
                    "description": desc,
                }
                cat_label = f"`{cat_obj.name}`" if cat_obj else "`None`"
                if snip_list:
                    snip_statuses = []
                    for s in snip_list:
                        fk, _ = self._lookup_alias_or_snippet(s)
                        if not fk and self.bot.get_command(s):
                            fk = "command"
                        snip_statuses.append(f"`{s}` ({fk or 'not found'})")
                    snip_label = ", ".join(snip_statuses)
                else:
                    snip_label = "`None`"

                summaries.append(
                    f"• **Route `{key}`:** {desc} (Aliases/Snippets: {snip_label}, Category: {cat_label}, Handoff: `{handoff_val}`)"
                )
            await self._save_routes(routes)

        raw_facts = parsed.get("facts")
        facts_list = [str(f).strip() for f in raw_facts if f and str(f).strip()] if isinstance(raw_facts, list) else []
        if not summaries and not facts_list:
            facts_list = [instruction.strip()]

        for fact in facts_list:
            count = await self._add_learned_item(fact)
            summaries.append(f"• **Memory (#{count}):** {fact}")

        await ctx.send("✅ **Updated Knowledge & Behavior:**\n" + "\n".join(summaries)[:1900])

    @aiticket.command(name="greeting")
    async def aiticket_greeting(self, ctx, name: str = None):
        if not name:
            current = await self._get_greeting_snippet()
            rule = await self._get_greeting_rule()
            msg = f"Current auto-greeting alias/snippet: `{current if current else 'None'}`"
            if rule:
                msg += f"\nGreeting rule: *{rule}*"
            await ctx.send(msg)
            return
        if name.lower() in ("none", "off", "clear"):
            await self._update_settings({"greeting_snippet": "", "greeting_rule": ""})
            await ctx.send("Cleared automatic new-ticket greeting and greeting rule.")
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
    async def aiticket_toggle(self, ctx):
        new_state = not await self._is_enabled()
        await self._update_settings({"enabled": new_state})
        await ctx.send(f"Support Auto-Responder is now **{'ON' if new_state else 'OFF'}**.")

    @aiticket.command(name="on", aliases=["enable"])
    async def aiticket_on(self, ctx):
        await self._update_settings({"enabled": True})
        await ctx.send("Support Auto-Responder is now **ON**.")

    @aiticket.command(name="off", aliases=["disable"])
    async def aiticket_off(self, ctx):
        await self._update_settings({"enabled": False})
        await ctx.send("Support Auto-Responder is now **OFF**.")

    @aiticket.command(name="info")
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
    async def aiticket_route(self, ctx):
        routes = await self._get_routes()
        if not routes:
            p = ctx.prefix
            await ctx.send(
                "No workflow routes set yet.\n"
                f"Teach one naturally with:\n`{p}aiticket teach when someone wants to appeal, send the -appeal alias and move the ticket to Appeals`"
            )
            return
        lines = []
        for name, cfg in routes.items():
            snip_list = self._get_route_snippets(cfg)
            if snip_list:
                parts = []
                for s in snip_list:
                    fk, _ = self._lookup_alias_or_snippet(s)
                    if not fk and self.bot.get_command(s):
                        fk = "command"
                    parts.append(f"`{s}` ({f'OK ({fk})' if fk else 'Not found'})")
                snip_display = ", ".join(parts)
            else:
                snip_display = "`None` (N/A)"

            cat_id = cfg.get("category_id")
            cat_obj = ctx.guild.get_channel(int(cat_id)) if cat_id else None
            cat_str = f"`{cat_obj.name}`" if cat_obj else (f"`{cat_id}` (missing)" if cat_id else "None")
            role_id = cfg.get("role_id")
            role_str = f"<@&{role_id}>" if role_id else "None"
            handoff = cfg.get("handoff", True)
            desc = cfg.get("description", "")
            lines.append(
                f"• **{name}** — Aliases/Snippets: {snip_display} | Category: {cat_str} | Ping: {role_str} | Handoff: `{handoff}`\n"
                f"  *Trigger:* {desc}"
            )
        await ctx.send("**Configured Workflow Routes:**\n" + "\n".join(lines)[:1900])

    @aiticket_route.command(name="remove", aliases=["delete", "del"])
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
    async def aiticket_autolearn(self, ctx):
        new_state = not await self._is_autolearn_enabled()
        await self._update_settings({"autolearn": new_state})
        await ctx.send(f"Auto-Learn on ticket close is now **{'ON' if new_state else 'OFF'}**.")

    @aiticket.command(name="memory", aliases=["list"])
    async def aiticket_memory(self, ctx):
        items = await self._get_learned_items()
        if not items:
            await ctx.send(f"Memory is empty. Use `{ctx.prefix}aiticket teach <info>` to add facts!")
            return
        lines = [f"**{i}.** {item}" for i, item in enumerate(items, start=1)]
        text = "\n".join(lines)
        await ctx.send(f"**Learned Knowledge ({len(items)}):**\n{text[:1900]}")

    @aiticket.command(name="forget", aliases=["delete", "remove"])
    async def aiticket_forget(self, ctx, index: int):
        removed = await self._remove_learned_item(index)
        if not removed:
            await ctx.send(f"Invalid number. Check `{ctx.prefix}aiticket memory` first.")
            return
        await ctx.send(f"🗑️ Removed item **#{index}**:\n> {removed}")

    @aiticket.command(name="model")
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
                    if kind == "command":
                        await self._invoke_modmail_command(thread, resolved_text)
                    else:
                        try:
                            await self._send_dm_and_log(
                                thread=thread,
                                text=resolved_text,
                                log_title=f"Support Team Auto-Greeting ({kind}: `{greeting_name}`)",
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
