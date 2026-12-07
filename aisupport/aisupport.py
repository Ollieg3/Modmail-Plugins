import asyncio
import copy
import json
import os
import re
import aiohttp
from bson import ObjectId
import discord
from discord.ext import commands


DEFAULT_MODEL = "openai/gpt-oss-120b"
FALLBACK_MODEL = "openai/gpt-oss-20b"
TRAINING_CHANNEL_ID = 1579471752445165729
STAFF_ROLE_ID = 1160260964545994762
EMBED_COLOR = 0xFB5204
GROQ_CHAT_URL = "https://api.groq.com/openai/v1/chat/completions"


def _extract_json_object(raw_text: str) -> dict | None:
    if not raw_text:
        return None
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text.strip(), flags=re.MULTILINE)
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", cleaned, flags=re.DOTALL)
        if not match:
            return None
        try:
            return json.loads(match.group(0))
        except json.JSONDecodeError:
            return None


def _is_greeting_only(text: str) -> bool:
    cleaned = re.sub(r"[^a-zA-Z\s!?]", "", (text or "").strip().lower()).strip()
    if not cleaned:
        return True
    greetings = {
        "hi", "hey", "hello", "yo", "sup", "hola", "gm", "gn",
        "good morning", "good afternoon", "good evening", "hiya", "heya",
    }
    return cleaned in greetings and len(cleaned.split()) <= 3


def _is_done_message(text: str) -> bool:
    cleaned = (text or "").strip().lower()
    if not cleaned:
        return False
    patterns = [
        r"\b(that'?s all|thats all|all good|no more questions|nothing else|i'?m good|im good|solved|resolved|thank you|thanks|ty|thx)\b",
    ]
    return any(re.search(p, cleaned) for p in patterns) and len(cleaned.split()) <= 10


def _make_embed(title: str, description: str, color: int = EMBED_COLOR) -> discord.Embed:
    return discord.Embed(
        title=title[:256],
        description=(description or "")[:4000],
        color=color,
    )


class AISupport(commands.Cog):
    """Formal-yet-friendly Modmail AI support cog using Groq, direct DM embeds, and alias routing."""

    def __init__(self, bot):
        self.bot = bot
        self.db = bot.api.db
        self.rules_coll = self.db["ai_support_rules"]
        self.threads_coll = self.db["ai_support_threads"]
        self.pending_coll = self.db["ai_support_pending"]
        self.settings_coll = self.db["ai_support_settings"]
        self.training_chat_coll = self.db["ai_support_training_chat"]

        self.api_key = os.getenv("GROQ_API_KEY", "").strip()
        self.model = os.getenv("GROQ_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL
        self.fallback_model = (
            os.getenv("GROQ_FALLBACK_MODEL", FALLBACK_MODEL).strip() or FALLBACK_MODEL
        )
        self.training_channel_id = TRAINING_CHANNEL_ID
        self.staff_role_id = STAFF_ROLE_ID

        self.http_session = None

    async def cog_load(self):
        self.http_session = aiohttp.ClientSession()

    async def cog_unload(self):
        if self.http_session and not self.http_session.closed:
            await self.http_session.close()

    async def _is_enabled(self) -> bool:
        doc = await self.settings_coll.find_one({"_id": "config"})
        if not doc:
            return True
        return bool(doc.get("enabled", True))

    async def _set_enabled(self, enabled: bool):
        await self.settings_coll.update_one(
            {"_id": "config"},
            {"$set": {"enabled": bool(enabled)}},
            upsert=True,
        )

    async def _call_single_model(
        self,
        model_name: str,
        system_instruction: str,
        user_prompt: str,
        max_tokens: int = 550,
        temperature: float = 0.25,
    ) -> tuple[str | None, str | None, int | None]:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": model_name,
            "messages": [
                {"role": "system", "content": system_instruction},
                {"role": "user", "content": user_prompt},
            ],
            "max_completion_tokens": max_tokens,
            "temperature": temperature,
        }

        try:
            async with self.http_session.post(
                GROQ_CHAT_URL, headers=headers, json=payload, timeout=25
            ) as resp:
                status = resp.status
                if status in {429, 500, 502, 503, 504}:
                    err_txt = (await resp.text())[:150]
                    return None, f"http_{status}: {err_txt}", status
                if status >= 400:
                    err_txt = (await resp.text())[:150]
                    return None, f"http_{status}: {err_txt}", status
                data = await resp.json()
                choices = data.get("choices") or []
                if not choices:
                    return None, "empty_choices", status
                content = ((choices[0].get("message") or {}).get("content") or "").strip()
                return (content or None), None, status
        except Exception as exc:
            return None, f"request_error: {exc}", None

    async def _call_groq(
        self,
        system_instruction: str,
        user_prompt: str,
        max_tokens: int = 550,
        temperature: float = 0.25,
    ) -> tuple[str | None, str | None]:
        if not self.api_key:
            return None, "GROQ_API_KEY is not set"

        models_to_try = [self.model]
        if self.fallback_model and self.fallback_model != self.model:
            models_to_try.append(self.fallback_model)

        last_err = "unknown_error"
        for idx, model_name in enumerate(models_to_try):
            attempts = 2 if idx == 0 else 1
            for attempt in range(attempts):
                text, err, status = await self._call_single_model(
                    model_name=model_name,
                    system_instruction=system_instruction,
                    user_prompt=user_prompt,
                    max_tokens=max_tokens,
                    temperature=temperature,
                )
                if text and not err:
                    return text, None
                last_err = err or "empty_response"
                if status in {429, 500, 502, 503, 504} and attempt + 1 < attempts:
                    await asyncio.sleep(1.5 * (attempt + 1))
                    continue
                break

        return None, last_err

    async def _get_rules(self) -> list[dict]:
        docs = []
        async for doc in self.rules_coll.find().sort("_id", 1):
            docs.append(doc)
        return docs

    def _format_rules_for_prompt(self, rules: list[dict]) -> str:
        if not rules:
            return "No custom rules or FAQs stored yet."
        lines = []
        for idx, r in enumerate(rules, start=1):
            topic = r.get("topic", "General")
            content = r.get("content", "")
            lines.append(f"{idx}. [{topic}] {content}")
        return "\n".join(lines)

    async def _get_recent_context(self, channel, current_message, limit: int = 6) -> str:
        if not channel:
            return ""
        items = []
        try:
            async for msg in channel.history(limit=limit + 4):
                if msg.id == getattr(current_message, "id", None):
                    continue
                txt = (msg.content or "").strip()
                if not txt:
                    for emb in getattr(msg, "embeds", []) or []:
                        desc = (getattr(emb, "description", None) or "").strip()
                        if desc:
                            txt = desc
                            break
                if not txt:
                    continue
                if txt.startswith("Passing this over to staff") or txt.startswith("Handing over to staff"):
                    continue
                who = "User" if not getattr(msg.author, "bot", False) else "Support"
                items.append(f"{who}: {txt[:240]}")
                if len(items) >= limit:
                    break
        except Exception:
            pass
        items.reverse()
        return "\n".join(items)

    async def _get_training_history(self, limit: int = 8) -> list[dict]:
        docs = []
        async for doc in self.training_chat_coll.find().sort("_id", -1).limit(limit):
            docs.append(doc)
        docs.reverse()
        return docs

    async def _append_training_history(self, role: str, text: str):
        if not text:
            return
        await self.training_chat_coll.insert_one({
            "role": role,
            "text": text[:600],
        })
        total = await self.training_chat_coll.count_documents({})
        if total > 30:
            oldest = []
            async for doc in self.training_chat_coll.find().sort("_id", 1).limit(total - 30):
                oldest.append(doc["_id"])
            if oldest:
                await self.training_chat_coll.delete_many({"_id": {"$in": oldest}})

    async def _get_training_channel(self):
        if not self.training_channel_id:
            return None
        ch = self.bot.get_channel(self.training_channel_id)
        if ch:
            return ch
        try:
            return await self.bot.fetch_channel(self.training_channel_id)
        except Exception:
            return None

    async def _get_modmail_thread_for_channel(self, channel):
        if not channel:
            return None
        if hasattr(self.bot, "threads") and hasattr(self.bot.threads, "find"):
            try:
                t = await self.bot.threads.find(channel=channel)
                if t:
                    return t
            except Exception:
                pass
        threads_cog = self.bot.get_cog("Threads")
        if threads_cog and hasattr(threads_cog, "convert"):
            try:
                t = await threads_cog.convert(channel)
                if t:
                    return t
            except Exception:
                pass
        return None

    async def _resolve_recipient_user(self, channel, thread, fallback_message=None):
        recipient = getattr(thread, "recipient", None)
        if recipient and hasattr(recipient, "send"):
            return recipient

        recipient_id = getattr(thread, "id", None)
        if not recipient_id and channel:
            try:
                async for msg in channel.history(limit=10):
                    for emb in getattr(msg, "embeds", []) or []:
                        text_blobs = [
                            getattr(emb, "description", "") or "",
                            getattr(getattr(emb, "footer", None), "text", "") or "",
                        ]
                        for f in getattr(emb, "fields", []) or []:
                            text_blobs.append(getattr(f, "value", "") or "")
                        joined = " ".join(text_blobs)
                        m = re.search(r"\b(\d{17,20})\b", joined)
                        if m:
                            recipient_id = int(m.group(1))
                            break
                    if recipient_id:
                        break
            except Exception:
                pass

        if recipient_id:
            user = self.bot.get_user(int(recipient_id))
            if user:
                return user
            try:
                return await self.bot.fetch_user(int(recipient_id))
            except Exception:
                pass

        if fallback_message and getattr(fallback_message, "author", None) and not fallback_message.author.bot:
            return fallback_message.author
        return None

    async def _send_ticket_reply(self, channel, thread, text: str, fallback_message=None):
        """Sends the AI reply embed directly to the user's DM and mirrors it in the ticket channel."""
        clean_text = (text or "").strip()
        if not clean_text:
            return False

        user_embed = _make_embed("Support", clean_text)
        recipient = await self._resolve_recipient_user(channel, thread, fallback_message=fallback_message)

        if recipient and hasattr(recipient, "send"):
            await recipient.send(embed=user_embed)
            if channel:
                try:
                    staff_embed = _make_embed("AI Reply", clean_text)
                    staff_embed.set_footer(text=f"Sent to {recipient}")
                    await channel.send(embed=staff_embed)
                except Exception:
                    pass
            return True

        if thread and hasattr(thread, "reply"):
            await thread.reply(embed=user_embed)
            return True
        if channel:
            await channel.send(embed=user_embed)
            return True
        return False

    async def _build_command_context(self, channel, base_message, content: str, actor=None):
        """Builds a command Context in a ticket channel mirroring StickyPanel's invocation style."""
        if not channel:
            return None, None
        msg = base_message
        if msg is None:
            try:
                async for m in channel.history(limit=1):
                    msg = m
                    break
            except Exception:
                msg = None
        if msg is None:
            return None, None

        cloned = copy.copy(msg)
        cloned.content = content
        cloned.author = actor or self.bot.user

        ctx = await self.bot.get_context(cloned)
        ctx.author = actor or self.bot.user
        return ctx, cloned

    async def _invoke_command_text(self, channel, base_message, full_text: str, actor=None) -> bool:
        """Invokes a command/alias or snippet in `channel` using the same pattern as StickyPanel."""
        ctx, cloned_msg = await self._build_command_context(channel, base_message, full_text, actor=actor)
        if not ctx or not cloned_msg:
            return False

        if ctx.command:
            await ctx.command.invoke(ctx)
            return True

        raw_name = full_text.lstrip("-!./?").strip().split()[0] if full_text.strip() else ""
        if raw_name:
            snippets_cog = self.bot.get_cog("Snippets")
            if snippets_cog and hasattr(snippets_cog, "get_snippet") and hasattr(snippets_cog, "send_snippet"):
                try:
                    snippet = await snippets_cog.get_snippet(raw_name)
                    if snippet:
                        await snippets_cog.send_snippet(ctx, snippet)
                        return True
                except Exception:
                    pass

        await self.bot.process_commands(cloned_msg)
        return True

    async def _run_staff_alias(self, channel, alias_name: str, fallback_message=None) -> bool:
        """Runs a staff routing/action alias (without leading '-') in the ticket channel."""
        clean_alias = (alias_name or "").strip().lstrip("-").lower()
        if not clean_alias or not channel:
            return False
        try:
            return await self._invoke_command_text(
                channel,
                fallback_message,
                f"-{clean_alias}",
                actor=getattr(fallback_message, "author", None) or self.bot.user,
            )
        except Exception as e:
            print(f"[AISupport] Error running alias '-{clean_alias}': {e}")
            return False

    async def _ask_training_question(self, thread_id_str: str, channel_name: str, question: str):
        t_ch = await self._get_training_channel()
        if not t_ch or not question:
            return
        try:
            q_embed = _make_embed(
                f"Support Question • {channel_name}",
                f"{question}\n\n*Feel free to reply here with how you would like this handled.*",
            )
            q_embed.set_footer(text=f"Ticket ID: {thread_id_str}")
            prompt_msg = await t_ch.send(embed=q_embed)
            await self.pending_coll.insert_one({
                "prompt_message_id": prompt_msg.id,
                "thread_id": thread_id_str,
                "question": question,
            })
        except Exception:
            pass

    async def _handoff_to_staff(
        self,
        channel,
        thread_id_str: str,
        reason: str,
        training_question: str | None = None,
    ):
        await self.threads_coll.update_one(
            {"_id": thread_id_str},
            {"$set": {"human_takeover": True, "handoff_reason": reason}},
            upsert=True,
        )

        ping = f"<@&{self.staff_role_id}>" if self.staff_role_id else ""
        handoff_embed = _make_embed(
            "Staff Handoff",
            f"I'm passing this ticket over to our staff team ({reason}) so they can assist you directly.",
        )
        try:
            await channel.send(content=ping or None, embed=handoff_embed)
        except Exception:
            pass

        if training_question:
            ch_name = getattr(channel, "name", thread_id_str)
            await self._ask_training_question(thread_id_str, ch_name, training_question)

    async def _handle_ticket_message(self, channel, message, thread=None, is_opening: bool = False):
        if not await self._is_enabled():
            return

        tid = str(getattr(thread, "id", None) or channel.id)
        state = await self.threads_coll.find_one({"_id": tid}) or {}
        if state.get("human_takeover"):
            return

        user_text = (message.content or "").strip()

        if is_opening and _is_greeting_only(user_text):
            await self.threads_coll.update_one(
                {"_id": tid},
                {"$set": {"human_takeover": False, "awaiting_topic": True}},
                upsert=True,
            )
            return

        if not user_text:
            return

        if re.search(
            r"\b(human|staff|mod|moderator|admin|person|agent|support team)\b",
            user_text.lower(),
        ):
            await self._handoff_to_staff(channel, tid, "requested staff assistance")
            return

        if state.get("answered_once") and _is_done_message(user_text):
            try:
                await self._send_ticket_reply(
                    channel,
                    thread,
                    "You're very welcome! Please let us know if anything else comes up—otherwise a staff member will wrap this up shortly.",
                    fallback_message=message,
                )
                await self.threads_coll.update_one(
                    {"_id": tid},
                    {"$set": {"answered_once": False}},
                )
            except Exception:
                pass
            return

        rules = await self._get_rules()
        rules_text = self._format_rules_for_prompt(rules)
        recent_ctx = await self._get_recent_context(channel, message, limit=6)

        system_prompt = (
            "You are a polite, warm, and helpful Modmail support assistant.\n"
            "Your tone should be formal enough to be respectful, clear, and dependable, yet friendly and approachable—never stiff, robotic, or overly casual.\n"
            "Accuracy and rule-first priority:\n"
            "- Check STORED RULES & FAQS first. If one or more stored rules explain how to answer or route the user, set \"escalate\": false and give a clear, accurate reply grounded strictly in those rules.\n"
            "- If a stored rule specifies a staff routing/action alias for this topic (for example \"partners\"), put that alias name (without leading dash) in \"alias\"; otherwise set \"alias\": \"\".\n"
            "- Never invent facts, links, times, or policies that are not in STORED RULES & FAQS.\n"
            "- Only set \"escalate\": true when NO stored rule covers the request, or when the user asks for an individualized action/decision that isn't answered by a rule.\n"
            "- When escalating, set \"reply\": \"\", \"alias\": \"\", and write a concise \"training_question\" explaining what the user asked.\n"
            "Respond ONLY with valid JSON:\n"
            '{"escalate": false, "reply": "...", "alias": "", "reason": "...", "training_question": ""}\n\n'
            f"STORED RULES & FAQS:\n{rules_text}"
        )

        prompt_parts = []
        if recent_ctx:
            prompt_parts.append(f"RECENT TICKET MESSAGES:\n{recent_ctx}")
        prompt_parts.append(f"LATEST USER MESSAGE:\n{user_text}")
        user_prompt = "\n\n".join(prompt_parts)

        reply_text, err = await self._call_groq(
            system_instruction=system_prompt,
            user_prompt=user_prompt,
            max_tokens=450,
            temperature=0.25,
        )

        if err or not reply_text:
            await self._handoff_to_staff(channel, tid, f"AI unavailable ({err})")
            return

        parsed = _extract_json_object(reply_text)
        if not parsed:
            await self._handoff_to_staff(
                channel,
                tid,
                "could not parse AI response",
                training_question=f'A user sent: "{user_text[:220]}" — how should staff respond or handle this?',
            )
            return

        if parsed.get("escalate"):
            q = (
                parsed.get("training_question")
                or f'A user asked: "{user_text[:220]}" — how should we answer or handle this?'
            ).strip()
            await self._handoff_to_staff(
                channel,
                tid,
                parsed.get("reason") or "needs staff assistance",
                training_question=q,
            )
            return

        answer = (parsed.get("reply") or "").strip()
        alias_name = (parsed.get("alias") or "").strip().lstrip("-")
        if not answer and not alias_name:
            await self._handoff_to_staff(
                channel,
                tid,
                "empty AI reply",
                training_question=f'A user asked: "{user_text[:220]}" — how should we respond?',
            )
            return

        try:
            if answer:
                await self._send_ticket_reply(channel, thread, answer, fallback_message=message)

            if alias_name:
                ran = await self._run_staff_alias(channel, alias_name, fallback_message=message)
                if ran:
                    await self.threads_coll.update_one(
                        {"_id": tid},
                        {"$set": {"human_takeover": True, "handoff_reason": f"routed via -{alias_name}"}},
                        upsert=True,
                    )
                    return

            await self.threads_coll.update_one(
                {"_id": tid},
                {"$set": {"human_takeover": False, "answered_once": True, "awaiting_topic": False}},
                upsert=True,
            )
        except Exception:
            await self._handoff_to_staff(channel, tid, "failed to send reply")

    @commands.Cog.listener()
    async def on_thread_ready(self, thread, *args, **kwargs):
        initial_message = kwargs.get("initial_message")
        if initial_message is None and len(args) >= 3:
            initial_message = args[2]
        channel = getattr(thread, "channel", None)
        if channel and initial_message and not getattr(initial_message.author, "bot", False):
            await self._handle_ticket_message(channel, initial_message, thread=thread, is_opening=True)

    @commands.Cog.listener()
    async def on_thread_reply(self, thread, *args, **kwargs):
        from_mod = kwargs.get("from_mod")
        message = kwargs.get("message")
        if from_mod is None and len(args) >= 1:
            from_mod = args[0]
        if message is None and len(args) >= 2:
            message = args[1]

        if not message or getattr(message.author, "bot", False):
            return
        if from_mod:
            await self.threads_coll.update_one(
                {"_id": str(thread.id)},
                {"$set": {"human_takeover": True, "handoff_reason": "staff replied"}},
                upsert=True,
            )
            return
        channel = getattr(thread, "channel", None)
        if channel:
            await self._handle_ticket_message(channel, message, thread=thread, is_opening=False)

    @commands.Cog.listener()
    async def on_thread_close(self, thread, *args, **kwargs):
        tid = str(thread.id)
        await self.threads_coll.delete_one({"_id": tid})

        if not await self._is_enabled():
            return

        t_ch = await self._get_training_channel()
        if not t_ch or not self.api_key:
            return

        log_doc = await self.db["logs"].find_one({"_id": tid})
        if not log_doc:
            return

        msgs = log_doc.get("messages") or []
        if len(msgs) < 2:
            return

        transcript_lines = []
        for m in msgs[-25:]:
            author = ((m.get("author") or {}).get("name") or m.get("author_name") or "User")
            content = (m.get("content") or "").strip()
            if content:
                transcript_lines.append(f"{author}: {content}")

        if not transcript_lines:
            return

        extract_prompt = (
            "Review this closed support ticket transcript (ignore usernames/IDs). "
            "If it shows a reusable rule, policy, or FAQ answer worth remembering for future tickets, "
            'return JSON: {"learn": true, "topic": "short topic", "rule": "concise rule/FAQ statement"}. '
            'If it was one-off, unclear, or not a reusable rule, return JSON: {"learn": false}.\n\n'
            "TRANSCRIPT:\n" + "\n".join(transcript_lines)
        )

        raw, err = await self._call_groq(
            system_instruction="Output only valid JSON.",
            user_prompt=extract_prompt,
            max_tokens=300,
            temperature=0.2,
        )
        if err or not raw:
            return

        data = _extract_json_object(raw)
        if not data or not data.get("learn"):
            return

        topic = str(data.get("topic") or "Learned FAQ").strip()[:80]
        rule_text = str(data.get("rule") or "").strip()[:500]
        if not rule_text:
            return

        try:
            prop_embed = _make_embed(
                f"Suggested Policy / FAQ • {topic}",
                f"{rule_text}\n\n*React with ✅ to add this or ❌ to leave it out.*",
            )
            prop_embed.set_footer(text=f"From closed ticket {tid}")
            proposal = await t_ch.send(embed=prop_embed)
            await proposal.add_reaction("✅")
            await proposal.add_reaction("❌")
            await self.pending_coll.insert_one({
                "proposal_message_id": proposal.id,
                "topic": topic,
                "rule": rule_text,
            })
        except Exception:
            pass

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload):
        if payload.user_id == getattr(self.bot.user, "id", None):
            return
        if payload.channel_id != self.training_channel_id:
            return

        emoji = str(payload.emoji)
        if emoji not in {"✅", "❌"}:
            return

        doc = await self.pending_coll.find_one({"proposal_message_id": payload.message_id})
        if not doc:
            return

        await self.pending_coll.delete_one({"_id": doc["_id"]})
        t_ch = await self._get_training_channel()
        if emoji == "✅":
            await self.rules_coll.insert_one({
                "topic": doc["topic"],
                "content": doc["rule"],
            })
            if t_ch:
                await t_ch.send(
                    embed=_make_embed(
                        "Noted",
                        f"I'll keep that in mind under **{doc['topic']}**: {doc['rule']}",
                    )
                )
        elif t_ch:
            await t_ch.send(
                embed=_make_embed("Got It", "Sounds good, I won't save that one.")
            )

    @commands.Cog.listener()
    async def on_message(self, message):
        if getattr(message.author, "bot", False) or not getattr(message, "guild", None):
            return

        prefixes = await self.bot.get_prefix(message)
        if isinstance(prefixes, str):
            prefixes = [prefixes]
        if any(message.content.startswith(p) for p in prefixes if p):
            return

        if self.training_channel_id and message.channel.id == self.training_channel_id:
            if not await self._is_enabled():
                return

            user_msg = message.content.strip()
            if not user_msg:
                return

            ref_id = getattr(getattr(message, "reference", None), "message_id", None)
            pending_q = None
            if ref_id:
                pending_q = await self.pending_coll.find_one({"prompt_message_id": ref_id})

            existing_rules = await self._get_rules()
            rules_json = json.dumps(
                [
                    {
                        "id": str(r["_id"]),
                        "topic": r.get("topic", ""),
                        "content": r.get("content", ""),
                    }
                    for r in existing_rules
                ],
                default=str,
            )

            history = await self._get_training_history(limit=8)
            history_text = "\n".join(
                f"{'Staff' if h.get('role') == 'user' else 'AI'}: {h.get('text', '')}"
                for h in history
            )

            context_note = ""
            if pending_q:
                context_note = (
                    f"This message is a reply to a ticket question: \"{pending_q.get('question', '')}\"\n"
                )

            convo_prompt = (
                "You are having a natural, friendly, collaborative conversation with staff in #ai-training "
                "about how to help users and what policies/FAQs to follow.\n"
                "Talk like a helpful teammate—conversational, clear, and natural.\n"
                "Whenever staff states a policy, rule, instruction, command/alias usage, or answer that should apply to future tickets "
                "(or answers a ticket question), set \"db_action\": \"add\" (or \"update\" / \"remove\" if modifying/removing an existing rule by id) "
                "and put the clean, accurate rule statement in \"content\". Only keep \"db_action\": \"none\" when staff is just chatting or asking a question.\n\n"
                f"{context_note}"
                f"Recent conversation:\n{history_text or '(none yet)'}\n\n"
                f"Current stored rules JSON:\n{rules_json}\n\n"
                f"Staff message:\n\"{user_msg}\"\n\n"
                "Respond ONLY with valid JSON:\n"
                '{"reply": "natural conversational response", "db_action": "none" | "add" | "update" | "remove", "id": null_or_id_str, "topic": "...", "content": "..."}'
            )

            raw, err = await self._call_groq(
                system_instruction="Output only valid JSON.",
                user_prompt=convo_prompt,
                max_tokens=500,
                temperature=0.35,
            )
            if err or not raw:
                await message.channel.send(
                    embed=_make_embed("Training Chat", f"Sorry, I hit a snag reaching Groq ({err}).")
                )
                return

            data = _extract_json_object(raw)
            if not data:
                await message.channel.send(
                    embed=_make_embed("Training Chat", "Sorry, I couldn't quite make sense of that response—could you try rephrasing?")
                )
                return

            db_action = (data.get("db_action") or "none").lower()
            saved_note = ""
            if db_action == "add" and (data.get("content") or "").strip():
                topic = str(data.get("topic") or "General").strip()[:80]
                content = str(data.get("content")).strip()[:500]
                await self.rules_coll.insert_one({"topic": topic, "content": content})
                if pending_q:
                    await self.pending_coll.delete_one({"_id": pending_q["_id"]})
                saved_note = f"\n\n*Saved rule ({topic}): {content}*"
            elif db_action == "update" and data.get("id") and (data.get("content") or "").strip():
                try:
                    oid = ObjectId(str(data["id"]))
                    update_fields = {"content": str(data["content"]).strip()[:500]}
                    if (data.get("topic") or "").strip():
                        update_fields["topic"] = str(data["topic"]).strip()[:80]
                    await self.rules_coll.update_one({"_id": oid}, {"$set": update_fields})
                    saved_note = f"\n\n*Updated rule: {update_fields['content']}*"
                except Exception:
                    pass
            elif db_action == "remove" and data.get("id"):
                try:
                    oid = ObjectId(str(data["id"]))
                    await self.rules_coll.delete_one({"_id": oid})
                    saved_note = "\n\n*Removed rule.*"
                except Exception:
                    pass

            reply_msg = (data.get("reply") or "").strip()
            if reply_msg or saved_note:
                final_text = f"{reply_msg}{saved_note}".strip()
                await self._append_training_history("user", user_msg)
                await self._append_training_history("assistant", reply_msg or final_text)
                await message.channel.send(embed=_make_embed("AI Support", final_text))
            return

        if getattr(message.author, "id", None) == getattr(self.bot.user, "id", None):
            return

        thread = await self._get_modmail_thread_for_channel(message.channel)
        if not thread:
            return

        recipient_id = getattr(getattr(thread, "recipient", None), "id", None)
        if recipient_id and message.author.id != recipient_id:
            await self.threads_coll.update_one(
                {"_id": str(thread.id)},
                {"$set": {"human_takeover": True, "handoff_reason": "staff replied"}},
                upsert=True,
            )
            return

        await self._handle_ticket_message(message.channel, message, thread=thread, is_opening=False)

    @commands.group(name="aisupport", invoke_without_command=True)
    @commands.is_owner()
    async def aisupport(self, ctx):
        """Manage AI support rules, enable state, channel ingest, and human handoff."""
        await ctx.send(
            embed=_make_embed(
                "AI Support Commands",
                "`enable` • `disable` • `status` • `rules` • `teach <topic> | <rule>` • `ingest <#channel> [limit]` • `resume`",
            )
        )

    @aisupport.command(name="teach")
    @commands.is_owner()
    async def teach_rule(self, ctx, *, text: str):
        """Directly save a rule: -aisupport teach Partnership | Use alias 'partners'."""
        if "|" in text:
            topic, content = text.split("|", 1)
            topic = topic.strip()[:80] or "General"
            content = content.strip()[:500]
        else:
            topic = "General"
            content = text.strip()[:500]

        if not content:
            await ctx.send(embed=_make_embed("Teach Rule", "Please provide a rule to save."))
            return

        await self.rules_coll.insert_one({"topic": topic, "content": content})
        await ctx.send(embed=_make_embed(f"Saved Rule • {topic}", content))

    @aisupport.command(name="enable")
    @commands.is_owner()
    async def enable_ai(self, ctx):
        await self._set_enabled(True)
        await ctx.send(embed=_make_embed("AI Support", "AI support is now **enabled**."))

    @aisupport.command(name="disable")
    @commands.is_owner()
    async def disable_ai(self, ctx):
        await self._set_enabled(False)
        await ctx.send(embed=_make_embed("AI Support", "AI support is now **disabled**."))

    @aisupport.command(name="status")
    @commands.is_owner()
    async def ai_status(self, ctx):
        enabled = await self._is_enabled()
        rules_count = await self.rules_coll.count_documents({})
        await ctx.send(
            embed=_make_embed(
                "AI Support Status",
                f"**Status:** {'Enabled' if enabled else 'Disabled'}\n"
                f"**Provider:** Groq\n"
                f"**Model:** `{self.model}` (fallback: `{self.fallback_model}`)\n"
                f"**Stored Rules:** `{rules_count}`",
            )
        )

    @aisupport.command(name="rules")
    @commands.is_owner()
    async def list_rules(self, ctx):
        rules = await self._get_rules()
        if not rules:
            await ctx.send(
                embed=_make_embed(
                    "Stored Rules",
                    "No rules stored yet. Chat with me in `#ai-training`, run `-aisupport teach Topic | Rule`, or run `-aisupport ingest #channel`.",
                )
            )
            return
        lines = [
            f"`{r['_id']}` • **{r.get('topic', 'General')}**: {r.get('content', '')}"
            for r in rules
        ]
        await ctx.send(embed=_make_embed("Stored Rules", "\n".join(lines)[:3900]))

    @aisupport.command(name="ingest")
    @commands.is_owner()
    async def ingest_channel(self, ctx, channel: discord.TextChannel, limit: int = 50):
        """Fast-train rules/FAQs by reading recent messages and embeds from a channel."""
        limit = max(5, min(int(limit), 150))
        snippets = []
        async for msg in channel.history(limit=limit):
            parts = []
            if (msg.content or "").strip():
                parts.append(msg.content.strip())
            for emb in getattr(msg, "embeds", []) or []:
                if getattr(emb, "title", None):
                    parts.append(str(emb.title))
                if getattr(emb, "description", None):
                    parts.append(str(emb.description))
                for f in getattr(emb, "fields", []) or []:
                    parts.append(f"{f.name}: {f.value}")
            joined = " | ".join(p for p in parts if p).strip()
            if joined:
                snippets.append(f"{msg.author.display_name}: {joined[:400]}")

        snippets.reverse()
        if not snippets:
            await ctx.send(
                embed=_make_embed("Fast Train", f"No readable text or embeds found in {channel.mention}.")
            )
            return

        prompt = (
            f"Extract clear, reusable server rules, policies, or FAQ answers from #{channel.name} messages below.\n"
            "Ignore casual chat, timestamps, or one-off greetings.\n"
            'Respond ONLY with valid JSON: {"rules": [{"topic": "short topic", "content": "concise rule/FAQ"}]}\n\n'
            "MESSAGES:\n" + "\n".join(snippets)[:7000]
        )

        raw, err = await self._call_groq(
            system_instruction="Output only valid JSON.",
            user_prompt=prompt,
            max_tokens=700,
            temperature=0.1,
        )
        if err or not raw:
            await ctx.send(
                embed=_make_embed("Fast Train Failed", f"Could not read/extract rules ({err}).")
            )
            return

        parsed = _extract_json_object(raw) or {}
        extracted = parsed.get("rules") or []
        added = []
        for item in extracted:
            if not isinstance(item, dict):
                continue
            topic = str(item.get("topic") or "General").strip()[:80]
            content = str(item.get("content") or "").strip()[:500]
            if content:
                await self.rules_coll.insert_one({"topic": topic, "content": content})
                added.append(f"• **{topic}**: {content}")

        if not added:
            await ctx.send(
                embed=_make_embed("Fast Train", f"No clear rules/FAQs extracted from {channel.mention}.")
            )
            return

        await ctx.send(
            embed=_make_embed(
                f"Learned {len(added)} Rule(s) From #{channel.name}",
                "\n".join(added)[:3900],
            )
        )

    @aisupport.command(name="resume")
    @commands.is_owner()
    async def resume_thread(self, ctx):
        thread = getattr(ctx, "thread", None) or await self._get_modmail_thread_for_channel(ctx.channel)
        tid = str(getattr(thread, "id", None) or ctx.channel.id)
        await self.threads_coll.update_one(
            {"_id": tid},
            {"$set": {"human_takeover": False}},
            upsert=True,
        )
        await ctx.send(embed=_make_embed("AI Support", "AI auto-reply re-enabled for this thread."))


async def setup(bot):
    await bot.add_cog(AISupport(bot))
