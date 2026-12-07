import json
import os
import re
import aiohttp
from discord.ext import commands


DEFAULT_MODEL = "gemini-3.8-flash"
TRAINING_CHANNEL_ID = 1579471752445165729
STAFF_ROLE_ID = 1160260964545994762
GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/models"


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


class AISupport(commands.Cog):
    """Self-learning Modmail AI auto-responder using Gemini with #ai-training and human handoff."""

    def __init__(self, bot):
        self.bot = bot
        self.db = bot.api.db
        self.rules_coll = self.db["ai_support_rules"]
        self.threads_coll = self.db["ai_support_threads"]
        self.pending_coll = self.db["ai_support_pending"]

        self.api_key = os.getenv("GEMINI_API_KEY", "").strip()
        self.model = os.getenv("GEMINI_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL
        self.training_channel_id = TRAINING_CHANNEL_ID
        self.staff_role_id = STAFF_ROLE_ID

        self.http_session = None

    async def cog_load(self):
        self.http_session = aiohttp.ClientSession()

    async def cog_unload(self):
        if self.http_session and not self.http_session.closed:
            await self.http_session.close()

    async def _call_gemini(
        self,
        system_instruction: str,
        user_prompt: str,
        max_tokens: int = 500,
    ) -> tuple[str | None, str | None]:
        """Returns (text, error_reason). If rate-limited or errored, text is None."""
        if not self.api_key:
            return None, "GEMINI_API_KEY is not set"

        url = f"{GEMINI_BASE_URL}/{self.model}:generateContent"
        headers = {
            "x-goog-api-key": self.api_key,
            "Content-Type": "application/json",
        }
        payload = {
            "systemInstruction": {
                "parts": [{"text": system_instruction}]
            },
            "contents": [
                {
                    "role": "user",
                    "parts": [{"text": user_prompt}],
                }
            ],
            "generationConfig": {
                "maxOutputTokens": max_tokens,
                "responseMimeType": "application/json",
            },
        }

        try:
            async with self.http_session.post(url, headers=headers, json=payload, timeout=20) as resp:
                if resp.status == 429:
                    return None, "rate_limited"
                if resp.status >= 400:
                    err_txt = await resp.text()
                    return None, f"http_{resp.status}: {err_txt[:150]}"
                data = await resp.json()
                candidates = data.get("candidates") or []
                if not candidates:
                    return None, "empty_candidates"
                parts = ((candidates[0].get("content") or {}).get("parts")) or []
                text = "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
                return (text or None), None
        except Exception as exc:
            return None, f"request_error: {exc}"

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

    async def _handoff_to_staff(self, thread, reason: str, training_question: str | None = None):
        """Marks thread as human-handled, pings staff, and optionally asks #ai-training."""
        tid = str(thread.id)
        await self.threads_coll.update_one(
            {"_id": tid},
            {"$set": {"human_takeover": True, "handoff_reason": reason}},
            upsert=True,
        )

        ping = f"<@&{self.staff_role_id}> " if self.staff_role_id else ""
        note = f"{ping}Handing over to staff ({reason}). AI is now paused on this thread."
        try:
            await thread.channel.send(note)
        except Exception:
            pass

        if training_question:
            t_ch = await self._get_training_channel()
            if t_ch:
                try:
                    prompt_msg = await t_ch.send(
                        f"**Question from ticket `{thread.channel.name}` (`{tid}`):**\n"
                        f"{training_question}\n"
                        f"*Reply to this message with the policy/answer so I know for next time.*"
                    )
                    await self.pending_coll.insert_one({
                        "prompt_message_id": prompt_msg.id,
                        "thread_id": tid,
                        "question": training_question,
                    })
                except Exception:
                    pass

    async def _handle_ticket_message(self, thread, message):
        tid = str(thread.id)
        state = await self.threads_coll.find_one({"_id": tid}) or {}
        if state.get("human_takeover"):
            return

        user_text = (message.content or "").strip()
        if not user_text:
            return

        if re.search(r"\b(human|staff|mod|moderator|admin|person|agent|support team)\b", user_text.lower()):
            await self._handoff_to_staff(thread, "user requested human staff")
            return

        rules = await self._get_rules()
        rules_text = self._format_rules_for_prompt(rules)

        system_prompt = (
            "You are a Discord Modmail support assistant. Answer user questions strictly using the stored rules and FAQs below.\n"
            "If the question is clearly answered by the rules/FAQs, set \"escalate\": false and write a clear, polite, concise reply.\n"
            "If the question is NOT covered by the rules/FAQs, involves a ban appeal/user report/sensitive issue, or you are unsure, "
            "set \"escalate\": true, set \"reply\": \"\", and write a concise \"training_question\" asking staff what policy to follow.\n"
            "Respond ONLY with valid JSON in this exact format:\n"
            '{"escalate": false, "reply": "...", "reason": "...", "training_question": ""}\n\n'
            f"STORED RULES & FAQS:\n{rules_text}"
        )

        reply_text, err = await self._call_gemini(
            system_instruction=system_prompt,
            user_prompt=user_text,
            max_tokens=450,
        )

        if err or not reply_text:
            await self._handoff_to_staff(thread, f"AI unavailable ({err})")
            return

        parsed = _extract_json_object(reply_text)
        if not parsed:
            await self._handoff_to_staff(thread, "could not parse AI response")
            return

        if parsed.get("escalate"):
            q = (parsed.get("training_question") or f"How should staff handle: \"{user_text[:200]}\"?").strip()
            await self._handoff_to_staff(thread, parsed.get("reason") or "needs human review", training_question=q)
            return

        answer = (parsed.get("reply") or "").strip()
        if not answer:
            await self._handoff_to_staff(thread, "empty AI answer")
            return

        try:
            await thread.reply(answer)
            await self.threads_coll.update_one(
                {"_id": tid},
                {"$set": {"human_takeover": False}},
                upsert=True,
            )
        except Exception:
            await self._handoff_to_staff(thread, "failed to send thread reply")

    @commands.Cog.listener()
    async def on_thread_ready(self, thread, creator, category, initial_message):
        if initial_message and not getattr(initial_message.author, "bot", False):
            await self._handle_ticket_message(thread, initial_message)

    @commands.Cog.listener()
    async def on_thread_reply(self, thread, from_mod, message):
        if getattr(message.author, "bot", False):
            return
        if from_mod:
            await self.threads_coll.update_one(
                {"_id": str(thread.id)},
                {"$set": {"human_takeover": True, "handoff_reason": "staff replied"}},
                upsert=True,
            )
            return
        await self._handle_ticket_message(thread, message)

    @commands.Cog.listener()
    async def on_thread_close(self, thread, closer, silent):
        tid = str(thread.id)
        await self.threads_coll.delete_one({"_id": tid})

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
            "return JSON: {\"learn\": true, \"topic\": \"short topic\", \"rule\": \"concise rule/FAQ statement\"}. "
            "If it was one-off, unclear, or not a reusable rule, return JSON: {\"learn\": false}.\n\n"
            "TRANSCRIPT:\n" + "\n".join(transcript_lines)
        )

        raw, err = await self._call_gemini(
            system_instruction="Output only valid JSON.",
            user_prompt=extract_prompt,
            max_tokens=300,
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
            proposal = await t_ch.send(
                f"**Proposed rule from closed ticket `{tid}`:**\n"
                f"**Topic:** {topic}\n"
                f"**Rule:** {rule_text}\n"
                f"*React with ✅ to save or ❌ to discard.*"
            )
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
        if emoji == "✅":
            await self.rules_coll.insert_one({
                "topic": doc["topic"],
                "content": doc["rule"],
            })
            t_ch = await self._get_training_channel()
            if t_ch:
                await t_ch.send(f"Saved rule under **{doc['topic']}**: {doc['rule']}")

    @commands.Cog.listener()
    async def on_message(self, message):
        if getattr(message.author, "bot", False):
            return
        if not self.training_channel_id or message.channel.id != self.training_channel_id:
            return

        prefixes = await self.bot.get_prefix(message)
        if isinstance(prefixes, str):
            prefixes = [prefixes]
        if any(message.content.startswith(p) for p in prefixes if p):
            return

        ref_id = getattr(getattr(message, "reference", None), "message_id", None)
        pending_q = None
        if ref_id:
            pending_q = await self.pending_coll.find_one({"prompt_message_id": ref_id})

        existing_rules = await self._get_rules()
        rules_json = json.dumps(
            [{"id": str(r["_id"]), "topic": r.get("topic", ""), "content": r.get("content", "")} for r in existing_rules],
            default=str,
        )

        context_note = ""
        if pending_q:
            context_note = f"Staff is answering this question from a ticket: \"{pending_q.get('question', '')}\"\n"

        train_prompt = (
            "You manage a Discord Modmail support knowledge base from natural-language staff messages.\n"
            f"{context_note}"
            f"Current rules JSON: {rules_json}\n\n"
            f"Staff message: \"{message.content.strip()}\"\n\n"
            "Decide whether to ADD a new rule, UPDATE an existing rule (by id), or REMOVE an existing rule (by id).\n"
            "Respond ONLY with valid JSON:\n"
            '{"action": "add" | "update" | "remove" | "none", "id": null_or_id_str, "topic": "...", "content": "...", "summary": "what changed"}'
        )

        raw, err = await self._call_gemini(
            system_instruction="Output only valid JSON.",
            user_prompt=train_prompt,
            max_tokens=350,
        )
        if err or not raw:
            await message.channel.send(f"Couldn't process training update ({err}).")
            return

        data = _extract_json_object(raw)
        if not data:
            await message.channel.send("Couldn't parse the rule update.")
            return

        action = (data.get("action") or "none").lower()
        if action == "add" and (data.get("content") or "").strip():
            topic = str(data.get("topic") or "General").strip()[:80]
            content = str(data.get("content")).strip()[:500]
            await self.rules_coll.insert_one({"topic": topic, "content": content})
            if pending_q:
                await self.pending_coll.delete_one({"_id": pending_q["_id"]})
            await message.channel.send(f"Added rule (**{topic}**): {content}")
        elif action == "update" and data.get("id") and (data.get("content") or "").strip():
            from bson import ObjectId
            try:
                oid = ObjectId(str(data["id"]))
                update_fields = {"content": str(data["content"]).strip()[:500]}
                if (data.get("topic") or "").strip():
                    update_fields["topic"] = str(data["topic"]).strip()[:80]
                await self.rules_coll.update_one({"_id": oid}, {"$set": update_fields})
                await message.channel.send(f"Updated rule: {data.get('summary') or update_fields['content']}")
            except Exception:
                await message.channel.send("Couldn't match that rule ID to update.")
        elif action == "remove" and data.get("id"):
            from bson import ObjectId
            try:
                oid = ObjectId(str(data["id"]))
                await self.rules_coll.delete_one({"_id": oid})
                await message.channel.send(f"Removed rule: {data.get('summary') or data['id']}")
            except Exception:
                await message.channel.send("Couldn't match that rule ID to remove.")
        else:
            await message.channel.send(data.get("summary") or "No rule change made.")

    @commands.group(name="aisupport", invoke_without_command=True)
    @commands.is_owner()
    async def aisupport(self, ctx):
        """Manage AI support rules and human handoff state."""
        await ctx.send("Subcommands: `rules`, `resume` (in a ticket thread)")

    @aisupport.command(name="rules")
    @commands.is_owner()
    async def list_rules(self, ctx):
        rules = await self._get_rules()
        if not rules:
            await ctx.send("No rules stored yet. Type in `#ai-training` to teach me!")
            return
        lines = [f"`{r['_id']}` • **{r.get('topic', 'General')}**: {r.get('content', '')}" for r in rules]
        await ctx.send("\n".join(lines)[:1900])

    @aisupport.command(name="resume")
    @commands.is_owner()
    async def resume_thread(self, ctx):
        if not getattr(ctx, "thread", None):
            await ctx.send("Run this inside a ticket thread.")
            return
        await self.threads_coll.update_one(
            {"_id": str(ctx.thread.id)},
            {"$set": {"human_takeover": False}},
            upsert=True,
        )
        await ctx.send("AI auto-reply re-enabled for this thread.")


async def setup(bot):
    await bot.add_cog(AISupport(bot))
