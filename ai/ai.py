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

# Public/approved channel IDs the bot can read across servers (no exec/staff leaks)
WATCH_CHANNEL_IDS = {
    1216414052629217394: "General / Info",
    1551201216560758975: "Announcements / Info",
    1302625390833172511: "Announcements / Info",
    432548876277252096: "Announcements / Info",
    1553727747333816380: "Announcements / Info",
    1095434260736905306: "Announcements / Info",
    1551232796092268684: "Announcements / Info",
    1551232619696488559: "Announcements / Info",
    1584313651052158986: "Announcements / Info",
    1552759131046154403: "Coming Sessions",
}

COMING_SESSIONS_CHANNEL_ID = 1552759131046154403


TEACH_PARSER_PROMPT = """You are a configuration parser for a Discord Modmail support plugin.
A staff member gave an `-aiticket teach` instruction in natural language.
Extract ALL configuration actions implied by their message and return VALID JSON ONLY in this exact structure:

{
  "greeting": {
    "set": false,
    "snippet": null,
    "rule": null
  },
  "role_lists": [
    {
      "label": "short_label_like_executives_or_staff",
      "role_id": "digits_only"
    }
  ],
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
- If they tell the bot to check a Discord role ID to know who holds a role/title/group (such as executives, staff, hosts, mods) and do NOT ask for an alias/snippet or category move, put it in `role_lists` with `label` and `role_id` digits, and leave `routes` empty `[]`.
- MULTI-STEP WORKFLOWS: If an instruction has a first step where the bot asks a question/clarifies BEFORE running aliases or handing off, and then different branches/aliases depending on the user's answer:
  1) Put a `facts` rule telling the bot to ask the first question and keep handling the ticket (`needs_staff: false`) BEFORE triggering the branch routes.
  2) Create a SEPARATE entry in `routes` for EACH branch/outcome with its own `snippets` (without leading `-`), `category`, `role_id`, `handoff`, and a clear `description` of when that specific branch applies. Never put mutually exclusive branch aliases into the same route.
- For normal single-step routes, put ALL mentioned aliases or snippets in `snippets` in execution order (without leading `-` or prefix). Use `[]` if none were mentioned.
- Set `handoff = false` only if they explicitly say the bot should keep handling/answering afterward; otherwise `true`.
- Put any factual info, server/game rules, FAQs, links, multi-step triage rules, or tone/personality instructions into `facts`.
- Never invent IDs or names that weren't mentioned or strongly implied; use `null` or `[]` when not applicable.
"""


LEARN_EXTRACTOR_PROMPT = """You analyze resolved Discord Modmail tickets (transcript, category moves, staff actions, known aliases/snippets, and EXISTING knowledge/routes) to propose smart, reusable updates.
Return VALID JSON ONLY in this exact format:

{
  "should_learn": false,
  "type": "none",
  "fact": null,
  "route": {
    "name": "short_snake_case_key",
    "snippets": [],
    "category": null,
    "handoff": true,
    "description": "When this route should trigger"
  }
}

Rules:
- If the ticket is private/one-off (a specific user's ban appeal, a report against a specific person, personal drama, or unresolved), set "should_learn": false and "type": "none".
- If EXISTING KNOWLEDGE or EXISTING ROUTES already covers the exact same answer/action with no correction or new detail, set "should_learn": false and "type": "none" to avoid duplicates.
- If the AI gave a wrong/incomplete answer and Staff corrected it, ALWAYS set "should_learn": true and write the corrected, clean rule.
- If staff answered a reusable question/policy/fact with text only (e.g., who holds a role/title, a command to use, a rule, a link, or a FAQ), set "should_learn": true, "type": "fact", and write ONE clean, self-contained sentence in "fact" (no ticket usernames or private details).
- If staff used a routing alias/command (excluding reply/close-only noise unless part of a workflow) or moved the ticket to a specific department category to handle a recurring type of request, set "should_learn": true, "type": "route", fill in "route" cleanly (without leading `-` on snippets), match any matching key from Known Modmail Aliases / Known Modmail Snippets into "snippets", and put any extra reply wording into "fact" (or null if none).
- NEVER combine mutually exclusive department aliases (like Operations vs. Communications/Comms) into the same route. If a ticket asks for one specific branch, set "snippets" to ONLY the alias used for that branch and state explicitly in "description" which branch it is for (and which it is NOT for).
"""


def build_system_prompt(
    server_info: str,
    learned_items: list[str],
    routes: dict,
    role_rosters: list[str] | None = None,
    channel_context: list[str] | None = None,
    greeting_sent: bool = False,
    greeting_rule: str = "",
) -> str:
    base_section = server_info.strip() if server_info.strip() else "No server overview set yet."
    learned_section = (
        "\n".join(f"- {item}" for item in learned_items[-35:])
        if learned_items
        else "None yet."
    )
    roster_section = (
        "\n".join(role_rosters)
        if role_rosters
        else "None configured."
    )
    channel_section = (
        "\n".join(channel_context)
        if channel_context
        else "No matching channel announcements found."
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
- If it matches, set "route" to that exact single route key and "needs_staff" to true.
- Otherwise set "route" to "none".

RULES FOR "reply" AND "needs_staff":
1. Write naturally like a real, helpful human support team member—warm, relaxed, and conversational, never robotic. Follow any tone/style/formatting instructions in Learned Knowledge.
2. Rely ONLY on the Server Info, Live Role Rosters, Relevant Channel Announcements/Embeds, Learned Knowledge, and current ticket conversation for facts.
3. NEVER guess or invent game mechanics, dates, ranks, perks, refunds, or rule outcomes.
4. When mentioning a channel by ID, output ONLY `<#channel_id>` (never `#name (<#channel_id>)`).
5. LIVE ROLE ROSTERS & MEMBER CHECKS: When a user asks who holds a role/title, who else is in a role, or whether a specific person/username is in a role, check LIVE ROLE ROSTERS directly. List the matching members or state clearly whether that person is or isn't in the roster with "route": "none" and "needs_staff": false.
6. COMING SESSIONS & ANNOUNCEMENTS: Use Relevant Channel Announcements/Embeds to answer questions about upcoming sessions, updates, giveaways, events, perks, rules, and schedules directly with "route": "none" and "needs_staff": false.
7. If a multi-step rule in Learned Knowledge says to ask a clarifying question first before triggering a route, ask that question with "route": "none" and "needs_staff": false until they answer.
8. If a message is completely off-topic and unrelated to the server, game, or support (e.g., recipes, homework, general trivia, random banter), politely tell them you can only help with server and support questions, do not fulfill the off-topic request, and set "needs_staff": false.
9. If a genuine support question is NOT answered below or requires senior staff/moderator action (such as ban/mute appeals, player reports, role/rank changes, or account issues), set "needs_staff": true and let them know naturally that someone from the team will look into it shortly (optionally asking 1-2 quick clarifying questions if helpful).
10. Never include raw user IDs, role IDs, or internal formatting tags (such as "username:" or "ID:") in replies to users; refer to people naturally by name or @username.
11. Keep "reply" clear and concise.
{greeting_note}

SERVER & RULES INFO:
{base_section[:1200]}

LIVE ROLE ROSTERS:
{roster_section}

RELEVANT CHANNEL ANNOUNCEMENTS & EMBEDS:
{channel_section}

LEARNED KNOWLEDGE & STYLE NOTES:
{learned_section}
"""


class LearnApprovalView(discord.ui.View):
    def __init__(self, cog, proposal: dict):
        super().__init__(timeout=None)
        self.cog = cog
        self.proposal = proposal

    async def _check_staff(self, interaction: discord.Interaction) -> bool:
        if interaction.guild and await self.cog._has_interaction_permission(interaction):
            return True
        await interaction.response.send_message("Only staff can approve or deny learned items.", ephemeral=True)
        return False

    @discord.ui.button(label="Approve & Save", style=discord.ButtonStyle.success, emoji="✅")
    async def approve(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_staff(interaction):
            return

        saved_notes = []
        ptype = str(self.proposal.get("type") or "fact").lower().strip()
        fact = (self.proposal.get("fact") or "").strip()
        route = self.proposal.get("route")

        if ptype == "route" and isinstance(route, dict) and route.get("name"):
            routes = await self.cog._get_routes()
            key = re.sub(r"[^a-z0-9_]+", "_", str(route["name"]).lower()).strip("_") or "learned_route"
            cat_obj = self.cog._find_category(interaction.guild, route.get("category"))
            prefix = getattr(self.cog.bot, "prefix", "-")
            snips = [
                str(s).lower().strip().lstrip(prefix)
                for s in (route.get("snippets") or [])
                if s and str(s).lower() not in ("none", "null")
            ]
            routes[key] = {
                "snippets": snips,
                "category_id": cat_obj.id if cat_obj else None,
                "role_id": None,
                "handoff": bool(route.get("handoff", True)),
                "description": str(route.get("description") or fact or "").strip(),
            }
            await self.cog._save_routes(routes)
            saved_notes.append(f"Route `{key}`")

        if fact:
            count = await self.cog._add_learned_item(fact)
            saved_notes.append(f"Memory (#{count})")

        for child in self.children:
            child.disabled = True

        emb = interaction.message.embeds[0] if interaction.message.embeds else discord.Embed(title="Proposed Auto-Learn Update")
        emb.color = discord.Color.green()
        summary = ", ".join(saved_notes) if saved_notes else "No changes"
        emb.set_footer(text=f"Approved by {interaction.user.display_name} • Saved: {summary}")
        await interaction.response.edit_message(embed=emb, view=self)

    @discord.ui.button(label="Deny", style=discord.ButtonStyle.danger, emoji="❌")
    async def deny(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._check_staff(interaction):
            return

        for child in self.children:
            child.disabled = True

        emb = interaction.message.embeds[0] if interaction.message.embeds else discord.Embed(title="Proposed Auto-Learn Update")
        emb.color = discord.Color.dark_grey()
        emb.set_footer(text=f"Denied by {interaction.user.display_name}")
        await interaction.response.edit_message(embed=emb, view=self)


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
        self.max_ai_turns_per_ticket = 5
        self._pending_tasks = {}
        self._pending_messages = {}
        self._mod_active_channels = set()
        self._routed_channels = set()
        self._greeted_channels = set()
        self._ai_reply_counts = {}
        self._ticket_actions = {}
        self._ticket_categories = {}
        self._ticket_logs = {}

        # Indexed messages/embeds/components from WATCH_CHANNEL_IDS
        self._channel_index = {}
        self._sync_task = None

    async def cog_load(self):
        self._sync_task = asyncio.create_task(self._initial_sync())

    def cog_unload(self):
        if self._sync_task and not self._sync_task.done():
            self._sync_task.cancel()

    # -------------------- WATCH CHANNEL INDEXING --------------------

    def _flatten_message(self, msg: discord.Message, label: str) -> str | None:
        parts = []
        if msg.content and msg.content.strip():
            parts.append(msg.content.strip())

        for emb in getattr(msg, "embeds", None) or []:
            if emb.title:
                parts.append(emb.title.strip())
            if emb.description:
                parts.append(emb.description.strip())
            for field in emb.fields:
                name = (field.name or "").strip()
                val = (field.value or "").strip()
                if name or val:
                    parts.append(f"{name}: {val}" if name else val)
            if emb.footer and emb.footer.text:
                parts.append(emb.footer.text.strip())

        # Extract Discord Components v2 text displays & nested containers (e.g. #rules-info)
        def _walk_components(comps):
            for comp in comps or []:
                txt = getattr(comp, "content", None)
                if isinstance(txt, str) and txt.strip():
                    parts.append(txt.strip())
                accessory = getattr(comp, "accessory", None)
                if accessory is not None:
                    _walk_components([accessory])
                children = getattr(comp, "children", None) or getattr(comp, "components", None)
                if children:
                    _walk_components(children)

        _walk_components(getattr(msg, "components", None))

        combined = " | ".join(p for p in parts if p)
        combined = re.sub(r"\s+", " ", combined).strip()
        if not combined:
            return None
        return combined[:550]

    async def _sync_watch_channels(self, limit_per_channel: int = 40) -> tuple[int, int]:
        synced_channels = 0
        total_items = 0
        for cid, label in WATCH_CHANNEL_IDS.items():
            chan = self.bot.get_channel(cid)
            if chan is None:
                try:
                    chan = await self.bot.fetch_channel(cid)
                except Exception as exc:
                    print(f"[AITickets] Could not fetch watch channel {cid}: {exc}")
                    continue
            if not hasattr(chan, "history"):
                continue

            entries = []
            try:
                async for msg in chan.history(limit=limit_per_channel, oldest_first=False):
                    flat = self._flatten_message(msg, label)
                    if not flat:
                        continue
                    ts = msg.created_at.strftime("%Y-%m-%d %H:%M UTC") if msg.created_at else ""
                    entries.append({
                        "channel_id": cid,
                        "channel_name": getattr(chan, "name", label),
                        "label": label,
                        "date": ts,
                        "text": flat,
                    })
            except Exception as exc:
                print(f"[AITickets] Failed to sync channel {cid}: {exc}")
                continue

            entries.reverse()
            self._channel_index[cid] = entries
            synced_channels += 1
            total_items += len(entries)
        return synced_channels, total_items

    async def _initial_sync(self):
        await self.bot.wait_until_ready()
        await asyncio.sleep(2)
        try:
            await self._sync_watch_channels(limit_per_channel=40)
        except Exception:
            pass

    def _retrieve_channel_context(self, query_text: str, max_items: int = 6) -> list[str]:
        if not self._channel_index:
            return []

        q_lower = (query_text or "").lower()
        stop_words = {
            "the", "and", "for", "that", "this", "with", "you", "your", "are",
            "have", "from", "what", "when", "where", "who", "how", "can", "will",
            "just", "about", "there", "here", "get", "does",
        }
        words = [w for w in re.findall(r"[a-z0-9]{3,}", q_lower) if w not in stop_words]

        synonyms = {
            "picture": ["image", "photo", "photos", "pic", "media", "attach", "embed"],
            "pictures": ["image", "photo", "photos", "pic", "media", "attach", "embed"],
            "pic": ["picture", "image", "photo", "photos", "media"],
            "perms": ["permission", "permissions", "role", "access", "level", "rank", "booster"],
            "perm": ["permission", "permissions", "role", "access", "level", "rank", "booster"],
            "image": ["picture", "photo", "photos", "pic", "media", "attach"],
            "media": ["picture", "image", "photo", "photos", "video", "attach"],
        }
        expanded = set(words)
        for w in words:
            if w in synonyms:
                expanded.update(synonyms[w])

        wants_sessions = any(k in q_lower for k in ("session", "coming", "next", "schedule", "time", "when", "host", "race", "event", "today", "tomorrow", "tonight"))

        scored = []
        for cid, entries in self._channel_index.items():
            if cid == COMING_SESSIONS_CHANNEL_ID and wants_sessions:
                for e in entries[-2:]:
                    scored.append((100, e))

            for e in entries:
                text_l = e["text"].lower()
                hits = sum(1 for w in expanded if w in text_l)
                if hits > 0:
                    scored.append((hits, e))

        scored.sort(key=lambda x: x[0], reverse=True)
        seen = set()
        results = []
        for _, e in scored:
            sig = e["text"][:100]
            if sig in seen:
                continue
            seen.add(sig)
            snippet = e["text"][:350]
            prefix = f"[{e['label']} • #{e['channel_name']}]"
            results.append(f"- {prefix} {snippet}")
            if len(results) >= max_items:
                break

        return results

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

    async def _has_interaction_permission(self, interaction: discord.Interaction) -> bool:
        class _ShimCtx:
            def __init__(self, bot, user, guild, channel):
                self.bot = bot
                self.author = user
                self.guild = guild
                self.channel = channel
                self.command = None

        shim = _ShimCtx(self.bot, interaction.user, interaction.guild, interaction.channel)
        if await self._has_bot_permission(shim):
            return True
        perms = getattr(interaction.user, "guild_permissions", None)
        return bool(perms and (perms.administrator or perms.manage_messages or perms.manage_guild))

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

    async def _get_channel_state_doc(self) -> dict:
        doc = await self.coll.find_one({"_id": "channel_states"})
        return doc or {}

    async def _is_channel_disabled(self, chan_id: int) -> bool:
        if chan_id in self._mod_active_channels:
            return True
        doc = await self._get_channel_state_doc()
        disabled = set(doc.get("disabled_channels") or [])
        if chan_id in disabled:
            self._mod_active_channels.add(chan_id)
            return True
        return False

    async def _is_channel_routed(self, chan_id: int) -> bool:
        if chan_id in self._routed_channels:
            return True
        doc = await self._get_channel_state_doc()
        routed = set(doc.get("routed_channels") or [])
        if chan_id in routed:
            self._routed_channels.add(chan_id)
            return True
        return False

    async def _mark_channel_disabled(self, chan_id: int) -> None:
        self._mod_active_channels.add(chan_id)
        await self.coll.update_one(
            {"_id": "channel_states"},
            {"$addToSet": {"disabled_channels": chan_id}},
            upsert=True,
        )

    async def _mark_channel_routed(self, chan_id: int) -> None:
        self._routed_channels.add(chan_id)
        await self.coll.update_one(
            {"_id": "channel_states"},
            {"$addToSet": {"routed_channels": chan_id}},
            upsert=True,
        )

    async def _clear_channel_ai_lock(self, chan_id: int) -> None:
        self._mod_active_channels.discard(chan_id)
        self._routed_channels.discard(chan_id)
        self._ai_reply_counts.pop(chan_id, None)
        await self.coll.update_one(
            {"_id": "channel_states"},
            {"$pull": {"disabled_channels": chan_id, "routed_channels": chan_id}},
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

    async def _get_handoff_category_id(self):
        settings = await self._get_settings()
        return settings.get("handoff_category_id")

    async def _get_greeting_snippet(self) -> str:
        settings = await self._get_settings()
        return str(settings.get("greeting_snippet", ""))

    async def _get_greeting_rule(self) -> str:
        settings = await self._get_settings()
        return str(settings.get("greeting_rule", ""))

    async def _get_review_channel_id(self):
        settings = await self._get_settings()
        return settings.get("review_channel_id")

    async def _get_routes(self) -> dict:
        doc = await self.coll.find_one({"_id": "routes"})
        return dict(doc.get("items", {})) if doc else {}

    async def _save_routes(self, routes: dict) -> None:
        await self.coll.update_one(
            {"_id": "routes"},
            {"$set": {"items": routes}},
            upsert=True,
        )

    async def _get_role_lists(self) -> dict:
        doc = await self.coll.find_one({"_id": "role_lists"})
        return dict(doc.get("items", {})) if doc else {}

    async def _save_role_lists(self, role_lists: dict) -> None:
        await self.coll.update_one(
            {"_id": "role_lists"},
            {"$set": {"items": role_lists}},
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
            items = items[-50:]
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

    # -------------------- LIVE ROLE ROSTER & MEMBER CONTEXT --------------------

    async def _resolve_role_rosters(self, guild: discord.Guild | None) -> list[str]:
        if not guild:
            return []
        role_lists = await self._get_role_lists()
        if not role_lists:
            return []

        if not guild.chunked:
            try:
                await guild.chunk(cache=True)
            except Exception:
                pass

        lines = []
        for label, role_id in role_lists.items():
            rid = int(role_id)
            role = guild.get_role(rid)
            role_members = list(getattr(role, "members", None) or [])
            if not role_members and getattr(guild, "members", None):
                role_members = [m for m in guild.members if any(r.id == rid for r in getattr(m, "roles", []))]
            members = [m for m in role_members if not getattr(m, "bot", False)]

            role_name = getattr(role, "name", label)
            if not members:
                lines.append(f"- {label} ({role_name}): None currently")
            else:
                names = ", ".join(
                    f"{m.display_name} (@{m.name})" if m.display_name.lower() != m.name.lower() else m.display_name
                    for m in members
                )
                lines.append(f"- {label} ({role_name}): {names}")
        return lines

    def _get_recipient_context(self, thread) -> str:
        recipient = getattr(thread, "recipient", None)
        guild = getattr(getattr(thread, "channel", None), "guild", None)
        if not recipient:
            return "Unknown user"
        base = f"{recipient}"
        if guild:
            member = guild.get_member(recipient.id)
            if member:
                roles = [r.name for r in member.roles if r.name != "@everyone"]
                role_str = ", ".join(roles) if roles else "None"
                label = f"{member.display_name} (@{member.name})" if member.display_name.lower() != member.name.lower() else member.display_name
                return f"{label} | Server Roles: {role_str}"
        return base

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
        delays = [2, 5, 10]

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
                is_conn_err = any(
                    k in err
                    for k in ("connection", "connect", "timeout", "timed out", "reset", "broken pipe", "eof", "apiconnection")
                )
                if (is_conn_err or "429" in err or "rate_limit" in err) and attempt < len(delays):
                    if is_conn_err and OpenAI and self.api_key:
                        self.client = OpenAI(
                            api_key=self.api_key,
                            base_url="https://api.groq.com/openai/v1",
                        )
                    await asyncio.sleep(delays[attempt])
                    continue
                raise

    # -------------------- ALIAS, SNIPPET & CATEGORY HELPERS --------------------

    def _make_virtual_message(self, base_msg, *, content: str, author):
        class _VirtualMessage:
            def __init__(self, wrapped, new_content, new_author):
                self._wrapped = wrapped
                self.id = 0
                self.content = new_content
                self.author = new_author
                self.attachments = []
                self.stickers = []

            async def delete(self, *args, **kwargs):
                return None

            def __getattr__(self, name):
                return getattr(self._wrapped, name)

        return _VirtualMessage(base_msg, content, author)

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
            fake_msg = self._make_virtual_message(ref_msg, content=full_command, author=invoker)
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
            try:
                await thread.channel.edit(
                    category=target_cat,
                    sync_permissions=True,
                    reason="Ticket Workflow Routing",
                )
            except TypeError:
                await thread.channel.edit(category=target_cat, reason="Ticket Workflow Routing")
                await thread.channel.edit(sync_permissions=True)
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

    async def _propose_learn_from_channel(self, channel) -> str | None:
        if not self.client:
            return None
        guild = getattr(channel, "guild", None)
        review_chan_id = await self._get_review_channel_id()
        review_chan = guild.get_channel(int(review_chan_id)) if (guild and review_chan_id) else None

        lines = list(self._ticket_logs.pop(channel.id, []))
        if len(lines) < 2:
            try:
                lines = await self._read_channel_transcript(channel, limit=25)
            except Exception:
                lines = []

        if len(lines) < 2:
            self._ticket_actions.pop(channel.id, None)
            self._ticket_categories.pop(channel.id, None)
            return None

        actions = list(dict.fromkeys(self._ticket_actions.pop(channel.id, [])))
        initial_cat_id = self._ticket_categories.pop(channel.id, None)
        current_cat_id = getattr(channel, "category_id", None)
        current_cat_name = getattr(getattr(channel, "category", None), "name", None) or "None"
        if initial_cat_id and current_cat_id and initial_cat_id != current_cat_id:
            actions.append(f"moved_to_category: {current_cat_name}")

        has_staff = any(line.startswith("Staff:") for line in lines) or bool(actions)
        if not has_staff:
            return None

        existing_facts = await self._get_learned_items()
        existing_routes = await self._get_routes()
        facts_block = "\n".join(f"- {f}" for f in existing_facts[-25:]) if existing_facts else "None."
        routes_block = "\n".join(
            f"- {k}: {v.get('description', '')} (aliases: {self._get_route_snippets(v)})"
            for k, v in existing_routes.items()
        ) if existing_routes else "None."

        known_aliases = sorted((getattr(self.bot, "aliases", None) or {}).keys())[:40]
        known_snippets = sorted((getattr(self.bot, "snippets", None) or {}).keys())[:40]
        alias_hint = ", ".join(known_aliases) if known_aliases else "None"
        snippet_hint = ", ".join(known_snippets) if known_snippets else "None"

        action_str = ", ".join(actions) if actions else "None"
        transcript = "\n".join(lines[-20:])

        prompt_text = (
            f"EXISTING KNOWLEDGE:\n{facts_block}\n\n"
            f"EXISTING ROUTES:\n{routes_block}\n\n"
            f"Known Modmail Aliases: {alias_hint}\n"
            f"Known Modmail Snippets: {snippet_hint}\n"
            f"Final Category: {current_cat_name}\n"
            f"Staff Commands/Aliases Used: {action_str}\n\n"
            f"Ticket Transcript:\n{transcript}"
        )

        try:
            raw = await self._generate_with_retry(
                LEARN_EXTRACTOR_PROMPT,
                prompt_text,
                json_mode=True,
            )
        except Exception as exc:
            err_l = str(exc).lower()
            if "400" in err_l or "failed_generation" in err_l or "validate json" in err_l or "failed to generate json" in err_l:
                raw = await self._generate_with_retry(
                    LEARN_EXTRACTOR_PROMPT,
                    prompt_text,
                    json_mode=False,
                )
            else:
                raise

        raw_clean = re.sub(
            r"^```(?:json)?\s*|\s*```$",
            "",
            (raw or "").strip(),
            flags=re.IGNORECASE | re.MULTILINE,
        ).strip()

        try:
            proposal = json.loads(raw_clean)
        except Exception:
            json_match = re.search(r"\{.*\}", raw_clean, flags=re.DOTALL)
            if json_match:
                try:
                    proposal = json.loads(json_match.group(0))
                except Exception:
                    proposal = None
            else:
                proposal = None

        if not isinstance(proposal, dict):
            return None

        if not proposal.get("should_learn"):
            return None

        ptype = str(proposal.get("type") or "fact").lower().strip()
        fact = (proposal.get("fact") or "").strip()
        route = proposal.get("route") if isinstance(proposal.get("route"), dict) else None

        if review_chan is None:
            if ptype == "route" and route and route.get("name"):
                routes = await self._get_routes()
                key = re.sub(r"[^a-z0-9_]+", "_", str(route["name"]).lower()).strip("_") or "learned_route"
                cat_obj = self._find_category(guild, route.get("category"))
                snips = [
                    str(s).lower().strip().lstrip(self.bot.prefix)
                    for s in (route.get("snippets") or [])
                    if s and str(s).lower() not in ("none", "null")
                ]
                routes[key] = {
                    "snippets": snips,
                    "category_id": cat_obj.id if cat_obj else None,
                    "role_id": None,
                    "handoff": bool(route.get("handoff", True)),
                    "description": str(route.get("description") or fact or "").strip(),
                }
                await self._save_routes(routes)
            if fact:
                await self._add_learned_item(fact)
            return fact or (route.get("name") if route else None)

        emb = discord.Embed(
            title="Proposed Auto-Learn Update",
            color=discord.Color.blurple(),
            timestamp=datetime.now(timezone.utc),
        )
        emb.add_field(name="Source Ticket", value=f"#{channel.name}", inline=True)
        emb.add_field(name="Type", value=ptype.title(), inline=True)
        emb.add_field(name="Observed Actions", value=action_str[:1024], inline=False)
        if fact:
            emb.add_field(name="Fact / Reply Guidance", value=fact[:1024], inline=False)
        if ptype == "route" and route:
            snips = ", ".join(f"`{s}`" for s in (route.get("snippets") or [])) or "None"
            emb.add_field(
                name=f"Route: `{route.get('name') or 'learned_route'}`",
                value=(
                    f"**Trigger:** {route.get('description') or 'N/A'}\n"
                    f"**Aliases/Snippets:** {snips}\n"
                    f"**Category:** `{route.get('category') or 'None'}`\n"
                    f"**Handoff:** `{bool(route.get('handoff', True))}`"
                )[:1024],
                inline=False,
            )

        await review_chan.send(embed=emb, view=LearnApprovalView(self, proposal))
        return fact or (route.get("name") if route else None)

    async def _extract_and_save_from_channel(self, channel) -> str | None:
        return await self._propose_learn_from_channel(channel)

    # -------------------- AUTO-REPLY & WORKFLOW EXECUTION --------------------

    async def _queue_user_message(self, thread, text: str) -> None:
        text = text.strip()
        if not text:
            return

        chan_id = thread.channel.id
        if await self._is_channel_disabled(chan_id):
            return
        if self._ai_reply_counts.get(chan_id, 0) >= self.max_ai_turns_per_ticket:
            return

        self._pending_messages.setdefault(chan_id, []).append(text)
        existing = self._pending_tasks.get(chan_id)
        if existing and not existing.done():
            existing.cancel()

        self._pending_tasks[chan_id] = asyncio.create_task(self._flush_after_delay(thread))

    def _parse_ai_decision(self, raw_text: str) -> dict:
        cleaned = re.sub(
            r"^```(?:json)?\s*|\s*```$",
            "",
            (raw_text or "").strip(),
            flags=re.IGNORECASE | re.MULTILINE,
        ).strip()
        try:
            data = json.loads(cleaned)
            if isinstance(data, dict):
                return {
                    "route": str(data.get("route", "none")).lower().strip(),
                    "needs_staff": bool(data.get("needs_staff", False)),
                    "reply": str(data.get("reply", "")).strip(),
                }
        except Exception:
            pass
        match = re.search(r"\{.*\}", cleaned, flags=re.DOTALL)
        if match:
            try:
                data = json.loads(match.group(0))
                if isinstance(data, dict):
                    return {
                        "route": str(data.get("route", "none")).lower().strip(),
                        "needs_staff": bool(data.get("needs_staff", False)),
                        "reply": str(data.get("reply", "")).strip(),
                    }
            except Exception:
                pass
        return {"route": "none", "needs_staff": False, "reply": cleaned}

    async def _send_dm_and_log(self, thread, text: str, log_title: str, color: discord.Color, footer: str = None, ping: str = None) -> None:
        role_mentions = re.findall(r"<@&\d+>", text)
        clean_dm_text = re.sub(r"\n?\s*<@&\d+>\s*\n?", "\n", text)
        trimmed = self._clean_reply_text(clean_dm_text)[:1900]

        extra_pings = " ".join(dict.fromkeys(role_mentions))
        combined_ping = " ".join(p for p in (ping, extra_pings) if p).strip() or None

        if not trimmed:
            if combined_ping:
                await thread.channel.send(content=combined_ping)
            return

        guild = getattr(thread.channel, "guild", None)
        bot_member = getattr(guild, "me", None) or self.bot.user

        ref_msg = None
        try:
            async for m in thread.channel.history(limit=5):
                ref_msg = m
                break
        except Exception:
            pass

        if ref_msg is not None and hasattr(thread, "reply"):
            fake_msg = self._make_virtual_message(ref_msg, content=trimmed, author=bot_member)
            await thread.reply(fake_msg)
            if combined_ping:
                await thread.channel.send(content=combined_ping)
            return

        now = datetime.now(timezone.utc)
        mod_color = getattr(self.bot, "mod_color", discord.Color.blurple())
        user_embed = discord.Embed(description=trimmed, color=mod_color, timestamp=now)
        user_embed.set_author(name="Support Team")
        await thread.recipient.send(embed=user_embed)

        log_embed = discord.Embed(title=log_title, description=trimmed, color=color, timestamp=now)
        if footer:
            log_embed.set_footer(text=footer)
        await thread.channel.send(content=combined_ping, embed=log_embed)

    async def _deliver_reply(self, thread, decision: dict, routes: dict) -> None:
        chan_id = thread.channel.id
        route_key = decision.get("route", "none")
        route_cfg = routes.get(route_key)
        needs_staff = bool(decision.get("needs_staff", False))
        reply_text = decision.get("reply", "")
        reply_messages = [reply_text] if reply_text else []

        used_actions = []
        pending_commands = []
        moved_cat_name = None
        cat_id = None
        ping_text = None

        # Single-route lock: never run a second route/category move on an already-routed ticket
        if route_cfg and await self._is_channel_routed(chan_id):
            route_cfg = None
            pending_commands = []
        elif route_cfg and (route_cfg.get("handoff", True) or route_cfg.get("category_id")):
            await self._mark_channel_routed(chan_id)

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
                            pending_commands.append(parsed)
                    used_actions.append(f"Alias: `{action_name}`")
                elif kind == "snippet" and raw_val:
                    dm_replies.append(self._substitute_thread_vars(raw_val, thread))
                    used_actions.append(f"Snippet: `{action_name}`")
                else:
                    cmd_obj = self.bot.get_command(action_name)
                    if cmd_obj is not None:
                        pending_commands.append(f"{self.bot.prefix}{action_name}")
                        used_actions.append(f"Cmd: `{action_name}`")

            if dm_replies:
                reply_messages = ([reply_text] + dm_replies) if reply_text else dm_replies
            elif action_names and used_actions:
                reply_messages = [reply_text] if reply_text else []

            cat_id = route_cfg.get("category_id")
            role_id = route_cfg.get("role_id")
            if role_id:
                ping_text = f"<@&{role_id}>"

        if needs_staff:
            await self._mark_channel_disabled(chan_id)

        # Only use the default handoff ping if no route-specific role_id is set
        # and we are NOT running a Modmail alias/command that already handles pings.
        if not ping_text and needs_staff and not pending_commands:
            default_ping = await self._get_handoff_ping()
            if default_ping:
                ping_text = default_ping

        # Skip fallback category move if the route's alias/command already handles moving.
        if needs_staff and not cat_id and not pending_commands:
            fallback_cat_id = await self._get_handoff_category_id()
            if fallback_cat_id:
                cat_id = fallback_cat_id

        status_bits = []
        if route_cfg:
            status_bits.append(f"Route: `{route_key}`")
        status_bits.extend(used_actions)

        if reply_messages:
            self._ai_reply_counts[chan_id] = self._ai_reply_counts.get(chan_id, 0) + 1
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
        elif ping_text or used_actions or cat_id:
            await thread.channel.send(content=ping_text, embed=discord.Embed(
                title="Workflow Route Executed",
                description=" • ".join(status_bits) if status_bits else f"Route: `{route_key}`",
                color=discord.Color.orange(),
                timestamp=datetime.now(timezone.utc),
            ))

        if cat_id:
            try:
                moved_cat_name = await self._move_thread_to_category(thread, cat_id)
                if moved_cat_name:
                    await thread.channel.send(f"📂 Moved ticket to category **`{moved_cat_name}`** (permissions synced).")
            except Exception as exc:
                await thread.channel.send(f"⚠️ Could not move ticket category: `{exc}`")

        for cmd_line in pending_commands:
            await self._invoke_modmail_command(thread, cmd_line)

    async def _flush_after_delay(self, thread) -> None:
        chan_id = thread.channel.id
        try:
            await asyncio.sleep(self.debounce_seconds)
        except asyncio.CancelledError:
            return

        messages = self._pending_messages.pop(chan_id, [])
        self._pending_tasks.pop(chan_id, None)
        if not messages or await self._is_channel_disabled(chan_id):
            return
        if not await self._is_enabled() or OpenAI is None or not self.client:
            return

        history_lines = await self._read_channel_transcript(thread.channel, limit=8)
        combined_text = "\n".join(messages)
        user_context = self._get_recipient_context(thread)
        if history_lines:
            context_block = "\n".join(history_lines[-4:])
            prompt = (
                f"Ticket Opener: {user_context}\n"
                f"Recent Ticket History:\n{context_block}\n\n"
                f"Latest User Message:\n{combined_text}"
            )
        else:
            prompt = f"Ticket Opener: {user_context}\nUser Message:\n{combined_text}"

        server_info = await self._get_server_info()
        learned_items = await self._get_learned_items()
        routes = await self._get_routes()
        role_rosters = await self._resolve_role_rosters(getattr(thread.channel, "guild", None))
        channel_context = self._retrieve_channel_context(combined_text + " " + " ".join(history_lines[-3:]))
        greeting_rule = await self._get_greeting_rule()
        was_greeted = chan_id in self._greeted_channels
        self._greeted_channels.discard(chan_id)

        system_prompt = build_system_prompt(
            server_info,
            learned_items,
            routes,
            role_rosters=role_rosters,
            channel_context=channel_context,
            greeting_sent=was_greeted,
            greeting_rule=greeting_rule,
        )

        try:
            async with thread.channel.typing():
                try:
                    raw_reply = await self._generate_with_retry(system_prompt, prompt, json_mode=True)
                except Exception as exc:
                    err_l = str(exc).lower()
                    if "400" in err_l or "failed_generation" in err_l or "failed to generate json" in err_l or "validate json" in err_l:
                        raw_reply = await self._generate_with_retry(system_prompt, prompt, json_mode=False)
                    else:
                        raise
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
        role_lists = await self._get_role_lists()
        info = await self._get_server_info()
        greeting = await self._get_greeting_snippet()
        review_chan_id = await self._get_review_channel_id()
        review_display = f"<#{review_chan_id}>" if review_chan_id else "`None`"
        current_model = await self._get_model() if self.client else "N/A"
        indexed_total = sum(len(v) for v in self._channel_index.values())
        p = ctx.prefix
        await ctx.send(
            f"**Support Auto-Responder:** `{'ON' if enabled else 'OFF'}` | "
            f"**Auto-Learn:** `{'ON' if autolearn else 'OFF'}` | "
            f"**Review Channel:** {review_display} | "
            f"**Model:** `{current_model}`\n"
            f"**Watched Channels:** `{len(self._channel_index)}/{len(WATCH_CHANNEL_IDS)}` (`{indexed_total}` posts indexed) | "
            f"**Greeting:** `{greeting if greeting else 'None'}` | "
            f"**Server Info:** `{'Set' if info else 'Not set'}` | "
            f"**Learned Facts:** `{len(learned)}` | **Routes:** `{len(routes)}` | **Role Rosters:** `{len(role_lists)}`\n\n"
            f"**Setup & Training Commands:**\n"
            f"• `{p}aiticket resume` — Re-enable AI auto-replies in the current ticket\n"
            f"• `{p}aiticket sync` — Re-sync all watched channels, embeds & components now\n"
            f"• `{p}aiticket toggle` / `on` / `off` — Turn auto-replies on or off\n"
            f"• `{p}aiticket reviewchannel <#channel|off>` — Set where auto-learn approvals are sent\n"
            f"• `{p}aiticket handoffcat <name or ID|none>` — Set fallback category when AI hands off without a route\n"
            f"• `{p}aiticket teach <anything in plain English>` — Teach facts, rules, tone, greetings, roles, or multi-step routes\n"
            f"• `{p}aiticket roles` — View or remove live Discord role rosters\n"
            f"• `{p}aiticket greeting <alias_or_snippet|none>` — Set or clear the welcome greeting alias/snippet\n"
            f"• `{p}aiticket info <text>` — Set server/game overview & rules\n"
            f"• `{p}aiticket learn` — Propose/save reusable knowledge from this ticket\n"
            f"• `{p}aiticket memory` / `forget <#>` — View or delete learned facts\n"
            f"• `{p}aiticket routes` / `route add` / `route remove <name>` — Manage workflow routes"
        )

    @aiticket.command(name="resume", aliases=["enableticket", "unlock", "reopen"])
    async def aiticket_resume(self, ctx):
        """Re-enable AI auto-replies for the current ticket channel."""
        chan_id = ctx.channel.id
        await self._clear_channel_ai_lock(chan_id)
        await ctx.send("✅ Re-enabled AI auto-replies for this ticket.")

    @aiticket.command(name="sync", aliases=["resync", "refresh"])
    async def aiticket_sync(self, ctx):
        """Re-read recent messages, embeds & components from all watched channels."""
        async with ctx.typing():
            chans, items = await self._sync_watch_channels(limit_per_channel=40)
        await ctx.send(f"✅ Synced **`{chans}/{len(WATCH_CHANNEL_IDS)}`** watched channels (**`{items}`** messages/embeds indexed).")

    @aiticket.command(name="reviewchannel", aliases=["logchannel", "approvals"])
    async def aiticket_reviewchannel(self, ctx, channel: discord.TextChannel = None):
        if channel is None:
            await self._update_settings({"review_channel_id": None})
            await ctx.send("Cleared auto-learn review channel (auto-learn will save directly if enabled).")
            return
        await self._update_settings({"review_channel_id": channel.id})
        await ctx.send(f"✅ Auto-learn approval logs will now be sent to {channel.mention}.")

    def _extract_direct_role_instruction(self, instruction: str) -> tuple[str, int] | None:
        role_match = re.search(r"\brole\s+(\d{15,22})\b", instruction, flags=re.IGNORECASE)
        if not role_match:
            return None
        rid = int(role_match.group(1))
        label = "role_roster"
        who_match = re.search(r"\bwho\s+(?:the\s+)?([a-z0-9_ -]{2,35}?)\s+(?:are|is)\b", instruction, flags=re.IGNORECASE)
        if who_match:
            label = re.sub(r"[^a-z0-9_]+", "_", who_match.group(1).strip().lower()).strip("_") or "role_roster"
        else:
            about_match = re.search(r"\babout\s+(?:a\s+specific\s+)?([a-z0-9_ -]{2,30}?)\s*,?\s*check\b", instruction, flags=re.IGNORECASE)
            if about_match:
                label = re.sub(r"[^a-z0-9_]+", "_", about_match.group(1).strip().lower()).strip("_") or "role_roster"
        return label, rid

    def _extract_direct_route_instruction(self, instruction: str, prefix: str) -> dict | None:
        escaped_p = re.escape(prefix)
        alias_matches = re.findall(rf"(?:^|\s){escaped_p}([a-z0-9_-]+)\b", instruction, flags=re.IGNORECASE)
        if not alias_matches:
            alias_matches = re.findall(r"\b(?:alias|snippet)\s+[`'\"]?-?([a-z0-9_-]+)[`'\"]?", instruction, flags=re.IGNORECASE)

        cat_match = re.search(r"\bmove(?:\s+the\s+ticket)?\s+to\s+[`'\"]?([a-z0-9 _-]+?)[`'\"]?(?:,|\.| and | then |$)", instruction, flags=re.IGNORECASE)
        role_match = re.search(r"\b(?:ping|role)\s+<@&?(\d{15,22})>?", instruction, flags=re.IGNORECASE)

        if not alias_matches and not cat_match:
            return None

        trigger_match = re.search(
            r"\b(?:when|if)\s+(?:someone|anyone|a\s+user|they)\s+(?:asks?\s+about|wants?\s+to|has|says?)\s+([a-z0-9 _-]{3,40}?)(?:,|\.| run | use | send | move | hand |$)",
            instruction,
            flags=re.IGNORECASE,
        )
        raw_name = trigger_match.group(1) if trigger_match else (alias_matches[0] if alias_matches else "custom_route")
        route_name = re.sub(r"[^a-z0-9_]+", "_", raw_name.strip().lower()).strip("_")[:32] or "custom_route"

        handoff = not bool(re.search(r"\b(?:don'?t|do\s+not|no)\s+hand\s*off\b", instruction, flags=re.IGNORECASE))

        return {
            "name": route_name,
            "snippets": list(dict.fromkeys(s.lower() for s in alias_matches)),
            "category": cat_match.group(1).strip() if cat_match else None,
            "role_id": role_match.group(1) if role_match else None,
            "handoff": handoff,
            "description": instruction.strip(),
        }

    @aiticket.command(name="teach")
    async def aiticket_teach(self, ctx, *, instruction: str):
        direct_role = self._extract_direct_role_instruction(instruction)
        has_action_keyword = bool(re.search(r"\b(alias|snippet|category|move\s+to|-\w+)\b", instruction, flags=re.IGNORECASE))

        if not self.client:
            if direct_role:
                label, rid = direct_role
                role_lists = await self._get_role_lists()
                role_lists[label] = rid
                await self._save_role_lists(role_lists)
                await ctx.send(f"✅ Linked live role roster **`{label}`** to role `{rid}`.")
                return
            count = await self._add_learned_item(instruction)
            await ctx.send(f"✅ Saved to memory (total learned items: **{count}**):\n> {instruction}")
            return

        async with ctx.typing():
            try:
                try:
                    raw = await self._generate_with_retry(TEACH_PARSER_PROMPT, instruction, json_mode=True)
                except Exception as exc:
                    err_l = str(exc).lower()
                    if "400" in err_l or "failed_generation" in err_l or "failed to generate json" in err_l or "validate json" in err_l:
                        raw = await self._generate_with_retry(TEACH_PARSER_PROMPT, instruction, json_mode=False)
                    else:
                        raise
                raw_clean = re.sub(
                    r"^```(?:json)?\s*|\s*```$",
                    "",
                    (raw or "").strip(),
                    flags=re.IGNORECASE | re.MULTILINE,
                ).strip()
                parsed = json.loads(raw_clean)
                if not isinstance(parsed, dict):
                    parsed = {}
            except Exception:
                parsed = {"facts": [instruction.strip()]}

        summaries = []
        saved_role_roster = False

        if direct_role and not has_action_keyword:
            label, rid = direct_role
            role_lists = await self._get_role_lists()
            role_lists[label] = rid
            await self._save_role_lists(role_lists)
            role_obj = ctx.guild.get_role(rid) if ctx.guild else None
            role_label = f"`{role_obj.name}`" if role_obj else f"`{rid}`"
            summaries.append(f"• **Live Role Roster `{label}`:** linked to {role_label}")
            saved_role_roster = True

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

        raw_role_lists = parsed.get("role_lists")
        if isinstance(raw_role_lists, list) and raw_role_lists:
            role_lists = await self._get_role_lists()
            for rl in raw_role_lists:
                if not isinstance(rl, dict):
                    continue
                label = str(rl.get("label") or "").strip()
                digits = "".join(ch for ch in str(rl.get("role_id") or "") if ch.isdigit())
                if label and digits:
                    role_lists[label] = int(digits)
                    role_obj = ctx.guild.get_role(int(digits)) if ctx.guild else None
                    role_label = f"`{role_obj.name}`" if role_obj else f"`{digits}`"
                    summaries.append(f"• **Live Role Roster `{label}`:** linked to {role_label}")
                    saved_role_roster = True
            await self._save_role_lists(role_lists)

        raw_routes = parsed.get("routes")
        if (not isinstance(raw_routes, list) or not raw_routes) and not saved_role_roster:
            fallback_route = self._extract_direct_route_instruction(instruction, ctx.prefix)
            if fallback_route:
                raw_routes = [fallback_route]

        if isinstance(raw_routes, list) and raw_routes and not saved_role_roster:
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

    @aiticket.command(name="roles", aliases=["role", "roster"])
    async def aiticket_roles(self, ctx, action_or_label: str = None, role_id: str = None):
        role_lists = await self._get_role_lists()
        if not action_or_label:
            if not role_lists:
                await ctx.send(
                    f"No live role rosters set. Teach one with `{ctx.prefix}aiticket teach when someone asks who <group> are, check role <role_id>`."
                )
                return
            lines = []
            for lbl, rid in role_lists.items():
                role_obj = ctx.guild.get_role(int(rid)) if ctx.guild else None
                if role_obj:
                    members = [m.display_name for m in role_obj.members if not m.bot]
                    lines.append(f"• **{lbl}** (`{role_obj.name}`): {', '.join(members) if members else 'None currently'}")
                else:
                    lines.append(f"• **{lbl}**: Role ID `{rid}` (not found)")
            await ctx.send("**Live Role Rosters:**\n" + "\n".join(lines)[:1900])
            return

        target = role_id if action_or_label.lower() in ("remove", "delete", "del") and role_id else action_or_label
        clean = target.strip()
        if clean in role_lists:
            del role_lists[clean]
            await self._save_role_lists(role_lists)
            await ctx.send(f"🗑️ Removed live role roster **`{clean}`**.")
        else:
            await ctx.send(f"Role roster `{clean}` not found.")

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

    @aiticket.command(name="handoffcat", aliases=["handoffcategory", "fallbackcat"])
    async def aiticket_handoffcat(self, ctx, *, category: str = None):
        """Set or clear the category tickets move to when AI hands off without a specific route."""
        if not category:
            current = await self._get_handoff_category_id()
            if not current:
                await ctx.send(f"No default handoff category set. Use `{ctx.prefix}aiticket handoffcat <name or ID>`.")
            else:
                cat_obj = ctx.guild.get_channel(int(current)) if ctx.guild else None
                name = f"`{cat_obj.name}`" if cat_obj else f"`{current}`"
                await ctx.send(f"Default staff handoff category: {name}")
            return
        if category.lower() in ("none", "off", "clear"):
            await self._update_settings({"handoff_category_id": None})
            await ctx.send("Cleared default staff handoff category.")
            return
        cat_obj = self._find_category(ctx.guild, category)
        if not cat_obj:
            await ctx.send(f"Could not find a category matching `{category}`.")
            return
        await self._update_settings({"handoff_category_id": cat_obj.id})
        await ctx.send(f"✅ Default staff handoff category set to **`{cat_obj.name}`** (`{cat_obj.id}`).")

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

    @aiticket_route.command(name="add", aliases=["create", "set"])
    async def aiticket_route_add(self, ctx, name: str, action: str, *, description: str):
        key = name.lower().strip().replace(" ", "_")
        clean_action = action.lower().strip().lstrip(ctx.prefix)
        snip_list = [] if clean_action in ("none", "null", "-") else [clean_action]

        routes = await self._get_routes()
        routes[key] = {
            "snippets": snip_list,
            "category_id": None,
            "role_id": None,
            "handoff": True,
            "description": description.strip(),
        }
        await self._save_routes(routes)
        await ctx.send(f"✅ Saved route **`{key}`** → Alias/Snippet: `{clean_action}` | Handoff: `True`")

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
                learned = await self._propose_learn_from_channel(ctx.channel)
            except Exception as exc:
                await ctx.send(f"⚠️ Failed to learn from this ticket: `{exc}`")
                return

        if not learned:
            await ctx.send(
                "ℹ️ Nothing reusable found to propose or save. "
                f"You can still teach it manually with `{ctx.prefix}aiticket teach <info>`."
            )
            return

        review_chan_id = await self._get_review_channel_id()
        if review_chan_id:
            await ctx.send(f"🧠 Sent a proposed auto-learn update to <#{review_chan_id}> for approval.")
        else:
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

    # -------------------- DISCORD & MODMAIL EVENTS --------------------

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.channel.id not in WATCH_CHANNEL_IDS:
            return
        label = WATCH_CHANNEL_IDS[message.channel.id]
        flat = self._flatten_message(message, label)
        if not flat:
            return
        ts = message.created_at.strftime("%Y-%m-%d %H:%M UTC") if message.created_at else ""
        bucket = self._channel_index.setdefault(message.channel.id, [])
        bucket.append({
            "channel_id": message.channel.id,
            "channel_name": getattr(message.channel, "name", label),
            "label": label,
            "date": ts,
            "text": flat,
        })
        if len(bucket) > 60:
            self._channel_index[message.channel.id] = bucket[-60:]

    @commands.Cog.listener()
    async def on_command(self, ctx):
        if not ctx.guild or not ctx.channel or getattr(ctx.author, "bot", False):
            return
        chan_id = ctx.channel.id
        if chan_id not in self._mod_active_channels and chan_id not in self._ticket_categories:
            return
        cmd_name = (ctx.invoked_with or "").lower()
        if not cmd_name or cmd_name in ("ai", "aiticket", "reply", "r", "areply", "ar", "freply", "fr", "fareply", "far"):
            return
        raw_tail = ""
        if getattr(ctx, "message", None) and ctx.message.content:
            after = ctx.message.content.lstrip(ctx.prefix).strip()
            parts = after.split(None, 1)
            if len(parts) == 2:
                raw_tail = parts[1].strip()
        entry = f"command: {cmd_name}" + (f" ({raw_tail[:80]})" if raw_tail else "")
        self._ticket_actions.setdefault(chan_id, []).append(entry)

    @commands.Cog.listener()
    async def on_thread_ready(self, thread, creator, category, initial_message):
        chan_id = thread.channel.id
        self._ticket_categories[chan_id] = getattr(thread.channel, "category_id", None) or getattr(category, "id", None)
        if initial_message and initial_message.content:
            self._ticket_logs.setdefault(chan_id, []).append(f"User: {initial_message.content.strip()}")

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
                            self._greeted_channels.add(chan_id)
                        except Exception as exc:
                            await thread.channel.send(f"⚠️ Could not send auto-greeting: `{exc}`")

        if initial_message:
            await self._queue_user_message(thread, initial_message.content or "")

    @commands.Cog.listener()
    async def on_thread_reply(self, thread, from_mod, message, anonymous, plain):
        chan_id = thread.channel.id
        self._ticket_categories.setdefault(chan_id, getattr(thread.channel, "category_id", None))
        if message and message.content:
            author_id = getattr(getattr(message, "author", None), "id", None)
            if from_mod:
                speaker = "AI" if author_id == getattr(self.bot.user, "id", None) else "Staff"
            else:
                speaker = "User"
            self._ticket_logs.setdefault(chan_id, []).append(f"{speaker}: {message.content.strip()}")

        if from_mod:
            author_id = getattr(getattr(message, "author", None), "id", None)
            if author_id != getattr(self.bot.user, "id", None):
                await self._mark_channel_disabled(chan_id)
            return
        if message:
            await self._queue_user_message(thread, message.content or "")

    @commands.Cog.listener()
    async def on_thread_close(self, thread, closer, silent, delete_channel, message, scheduled):
        chan_id = thread.channel.id
        await self._clear_channel_ai_lock(chan_id)
        self._greeted_channels.discard(chan_id)

        if not await self._is_autolearn_enabled():
            self._ticket_actions.pop(chan_id, None)
            self._ticket_categories.pop(chan_id, None)
            self._ticket_logs.pop(chan_id, None)
            return
        try:
            await self._propose_learn_from_channel(thread.channel)
        except Exception as exc:
            review_chan_id = await self._get_review_channel_id()
            if review_chan_id and getattr(thread.channel, "guild", None):
                rc = thread.channel.guild.get_channel(int(review_chan_id))
                if rc:
                    await rc.send(f"⚠️ Auto-learn error on `#{thread.channel.name}`: `{exc}`")


async def setup(bot):
    await bot.add_cog(AITickets(bot))
