import os
import secrets
from urllib.parse import urlencode

import aiohttp
from aiohttp import web
from discord.ext import commands


class CustomLogviewer(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.db = bot.api.db
        self.config_coll = self.db["custom_logviewer_config"]
        self.logs_coll = self.db["logs"]

        self.client_id = os.getenv("OAUTH2_CLIENT_ID", "")
        self.client_secret = os.getenv("OAUTH2_CLIENT_SECRET", "")
        self.base_url = os.getenv("LOG_URL", "https://gokartingxtreme.apps.bot-hosting.cloud").rstrip("/")
        self.port = int(os.getenv("SERVER_PORT", "8080"))
        self.secret = os.getenv("LOGVIEWER_SESSION_SECRET") or secrets.token_urlsafe(32)

        self.sessions = {}
        self.runner = None
        self.site = None
        self.http_session = None

    async def cog_load(self):
        self.http_session = aiohttp.ClientSession()
        app = web.Application()
        app.router.add_get("/", self.handle_index)
        app.router.add_get("/login", self.handle_login)
        app.router.add_get("/callback", self.handle_callback)
        app.router.add_get("/logs/{log_id}", self.handle_view_log)

        self.runner = web.AppRunner(app)
        await self.runner.setup()
        self.site = web.TCPSite(self.runner, host="0.0.0.0", port=self.port)
        await self.site.start()

    async def cog_unload(self):
        if self.site:
            await self.site.stop()
        if self.runner:
            await self.runner.cleanup()
        if self.http_session and not self.http_session.closed:
            await self.http_session.close()

    async def get_config(self):
        doc = await self.config_coll.find_one({"_id": "settings"})
        return doc or {
            "_id": "settings",
            "allowed_roles": [],
            "allowed_users": [],
            "category_locks": {},
        }

    def get_session_user(self, request):
        token = request.cookies.get("lv_session")
        if not token:
            return None
        return self.sessions.get(token)

    def extract_category_key(self, log_doc):
        # Adjust these keys if your Modmail logs store category info under another field name
        for key in ("category_id", "category", "channel_category_id"):
            val = log_doc.get(key)
            if val is not None and str(val).strip():
                return str(val)
        return None

    async def can_view_log(self, discord_user_id: int, log_doc: dict) -> bool:
        cfg = await self.get_config()
        guild_id_raw = os.getenv("MODMAIL_GUILD_ID")
        guild = self.bot.get_guild(int(guild_id_raw)) if guild_id_raw and guild_id_raw.isdigit() else None
        member = guild.get_member(discord_user_id) if guild else None
        member_roles = {r.id for r in member.roles} if member else set()

        cat_key = self.extract_category_key(log_doc)
        locks = cfg.get("category_locks", {})

        # If this log's category/area has a lock rule, enforce ONLY that rule
        if cat_key and cat_key in locks:
            rule = locks[cat_key]
            locked_users = {int(u) for u in rule.get("users", [])}
            locked_roles = {int(r) for r in rule.get("roles", [])}
            return (discord_user_id in locked_users) or bool(member_roles & locked_roles)

        # Otherwise fall back to general viewer allowlist
        allowed_users = {int(u) for u in cfg.get("allowed_users", [])}
        allowed_roles = {int(r) for r in cfg.get("allowed_roles", [])}
        return (discord_user_id in allowed_users) or bool(member_roles & allowed_roles)

    async def handle_index(self, request):
        user = self.get_session_user(request)
        if not user:
            return web.Response(
                text='<h2>Modmail Logviewer</h2><a href="/login">Login with Discord</a>',
                content_type="text/html",
            )

        uid = int(user["id"])
        cursor = self.logs_coll.find().sort("_id", -1).limit(50)
        visible_links = []
        async for log_doc in cursor:
            if await self.can_view_log(uid, log_doc):
                lid = str(log_doc.get("_id"))
                visible_links.append(f'<li><a href="/logs/{lid}">Log {lid}</a></li>')

        body = "<h2>Recent Accessible Logs</h2><ul>" + "".join(visible_links) + "</ul>"
        return web.Response(text=body, content_type="text/html")

    async def handle_login(self, request):
        redirect_uri = f"{self.base_url}/callback"
        params = urlencode({
            "client_id": self.client_id,
            "response_type": "code",
            "scope": "identify",
            "redirect_uri": redirect_uri,
        })
        raise web.HTTPFound(f"https://discord.com/oauth2/authorize?{params}")

    async def handle_callback(self, request):
        code = request.query.get("code")
        if not code:
            return web.Response(text="Missing OAuth code", status=400)

        redirect_uri = f"{self.base_url}/callback"
        data = {
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
        }
        async with self.http_session.post("https://discord.com/api/oauth2/token", data=data) as resp:
            if resp.status != 200:
                return web.Response(text="OAuth token exchange failed", status=400)
            token_data = await resp.json()

        headers = {"Authorization": f"Bearer {token_data['access_token']}"}
        async with self.http_session.get("https://discord.com/api/users/@me", headers=headers) as resp:
            if resp.status != 200:
                return web.Response(text="Failed to fetch Discord user", status=400)
            user_data = await resp.json()

        session_token = secrets.token_urlsafe(24)
        self.sessions[session_token] = user_data
        response = web.HTTPFound("/")
        response.set_cookie("lv_session", session_token, httponly=True, samesite="Lax")
        raise response

    async def handle_view_log(self, request):
        user = self.get_session_user(request)
        if not user:
            raise web.HTTPFound("/login")

        log_id = request.match_info["log_id"]
        log_doc = await self.logs_coll.find_one({"_id": log_id})
        if not log_doc:
            return web.Response(text="Log not found", status=404)

        if not await self.can_view_log(int(user["id"]), log_doc):
            return web.Response(text="Access denied for this ticket category.", status=403)

        messages = log_doc.get("messages", [])
        lines = []
        for m in messages:
            author = m.get("author", {}).get("name", "Unknown")
            content = m.get("content", "")
            lines.append(f"<p><strong>{author}:</strong> {content}</p>")

        html = f"<h2>Ticket Log {log_id}</h2>" + "".join(lines)
        return web.Response(text=html, content_type="text/html")

    @commands.group(name="loglock", invoke_without_command=True)
    @commands.is_owner()
    async def loglock(self, ctx):
        """Manage viewer access and category locks."""
        await ctx.send("Subcommands: `allowuser`, `allowrole`, `lockrole`, `lockuser`, `unlock`")

    @loglock.command(name="allowuser")
    @commands.is_owner()
    async def allowuser(self, ctx, user_id: int):
        await self.config_coll.update_one(
            {"_id": "settings"},
            {"$addToSet": {"allowed_users": user_id}},
            upsert=True,
        )
        await ctx.send(f"Added user `{user_id}` to general viewer access.")

    @loglock.command(name="allowrole")
    @commands.is_owner()
    async def allowrole(self, ctx, role_id: int):
        await self.config_coll.update_one(
            {"_id": "settings"},
            {"$addToSet": {"allowed_roles": role_id}},
            upsert=True,
        )
        await ctx.send(f"Added role `{role_id}` to general viewer access.")

    @loglock.command(name="lockrole")
    @commands.is_owner()
    async def lockrole(self, ctx, category_key: str, role_id: int):
        await self.config_coll.update_one(
            {"_id": "settings"},
            {"$addToSet": {f"category_locks.{category_key}.roles": role_id}},
            upsert=True,
        )
        await ctx.send(f"Locked category `{category_key}` to include role `{role_id}`.")

    @loglock.command(name="lockuser")
    @commands.is_owner()
    async def lockuser(self, ctx, category_key: str, user_id: int):
        await self.config_coll.update_one(
            {"_id": "settings"},
            {"$addToSet": {f"category_locks.{category_key}.users": user_id}},
            upsert=True,
        )
        await ctx.send(f"Locked category `{category_key}` to include user `{user_id}`.")

    @loglock.command(name="unlock")
    @commands.is_owner()
    async def unlock(self, ctx, category_key: str):
        await self.config_coll.update_one(
            {"_id": "settings"},
            {"$unset": {f"category_locks.{category_key}": ""}},
        )
        await ctx.send(f"Removed category lock for `{category_key}`.")


async def setup(bot):
    await bot.add_cog(CustomLogviewer(bot))
