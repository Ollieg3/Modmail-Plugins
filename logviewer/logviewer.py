import html
import logging
import os
from typing import Optional
from urllib.parse import urlencode

import discord
from aiohttp import web
from aiohttp_session import get_session, setup as setup_session
from aiohttp_session.cookie_storage import EncryptedCookieStorage
from cryptography.fernet import Fernet
from discord.ext import commands

from core import checks
from core.models import PermissionLevel

logger = logging.getLogger("Modmail")

DISCORD_API_BASE = "https://discord.com/api/v10"
DISCORD_OAUTH_AUTHORIZE = "https://discord.com/api/oauth2/authorize"
DISCORD_OAUTH_TOKEN = "https://discord.com/api/oauth2/token"


class AuthLogviewer(commands.Cog):
    """Self-hosted Modmail logviewer with Discord OAuth2 and per-ticket/category role locks."""

    def __init__(self, bot):
        self.bot = bot
        self.db = bot.api.db
        self.coll = bot.plugin_db.get_partition(self)
        self.runner: Optional[web.AppRunner] = None
        self.site: Optional[web.TCPSite] = None
        self._webserver_task = None
        self._original_logs_cmd = None

        # Config & plugin settings state
        self.plugin_settings: dict[str, str] = {}
        self.category_locks: dict[str, list[int]] = {}
        self.base_viewer_roles: list[int] = []
        self.fernet_key: Optional[bytes] = None

    async def cog_load(self):
        await self._load_settings()
        self._hook_logs_command()
        self._webserver_task = self.bot.loop.create_task(self._start_webserver())
        self._webserver_task.add_done_callback(self._on_webserver_task_done)

    def _on_webserver_task_done(self, task):
        if task.cancelled():
            return
        exc = task.exception()
        if exc:
            logger.error("AuthLogviewer background task crashed", exc_info=exc)

    async def cog_unload(self):
        self._unhook_logs_command()
        if self._webserver_task and not self._webserver_task.done():
            self._webserver_task.cancel()
        if self.runner:
            await self.runner.cleanup()
            logger.info("AuthLogviewer web server stopped.")

    # ------------------------------------------------------------------
    # Database & Config Helpers
    # ------------------------------------------------------------------

    async def _load_settings(self):
        doc = await self.coll.find_one({"_id": "config"})
        if not doc:
            doc = {
                "_id": "config",
                "fernet_key": Fernet.generate_key().decode("utf-8"),
                "settings": {},
                "category_locks": {},
                "base_viewer_roles": [],
            }
            await self.coll.insert_one(doc)

        raw_key = doc.get("fernet_key")
        key_bytes = raw_key.encode("utf-8") if isinstance(raw_key, str) else raw_key
        try:
            if not key_bytes:
                raise ValueError("Empty Fernet key")
            Fernet(key_bytes)
            self.fernet_key = key_bytes
        except Exception:
            logger.warning("Invalid or missing Fernet key in DB; generating a new one.")
            self.fernet_key = Fernet.generate_key()
            await self.coll.update_one(
                {"_id": "config"},
                {"$set": {"fernet_key": self.fernet_key.decode("utf-8")}},
                upsert=True,
            )

        self.plugin_settings = dict(doc.get("settings", {}))
        self.category_locks = doc.get("category_locks", {})
        self.base_viewer_roles = [int(r) for r in doc.get("base_viewer_roles", [])]

    async def _save_settings(self):
        await self.coll.update_one(
            {"_id": "config"},
            {
                "$set": {
                    "settings": self.plugin_settings,
                    "category_locks": self.category_locks,
                    "base_viewer_roles": [str(r) for r in self.base_viewer_roles],
                }
            },
            upsert=True,
        )

    def _get_config_val(self, key: str, default: str = "") -> str:
        val = (
            self.plugin_settings.get(key)
            or self.bot.config.get(key)
            or os.getenv(key.upper())
        )
        if not val and key == "logviewer_port":
            val = os.getenv("SERVER_PORT") or os.getenv("PORT")
        return str(val).strip() if val else default

    def _can_member_view_log(self, member: Optional[discord.Member], log_doc: dict) -> bool:
        """Checks if a guild member is allowed to view a specific log document."""
        if not member:
            return False

        # Server owner or Discord Administrator always passes
        if member.id == member.guild.owner_id or member.guild_permissions.administrator:
            return True

        member_role_ids = {r.id for r in member.roles}
        allowed_roles = [int(r) for r in log_doc.get("allowed_roles", [])]

        # 1. If the log has explicit role locks, enforce them strictly
        if allowed_roles:
            return bool(member_role_ids.intersection(allowed_roles))

        # 2. Otherwise check custom base viewer roles if configured
        if self.base_viewer_roles:
            return bool(member_role_ids.intersection(self.base_viewer_roles))

        # 3. Fallback to Modmail's configured staff roles (Supporter / Moderator / Admin)
        level_perms = self.bot.config.get("level_permissions", {})
        for level_name in ("SUPPORTER", "MODERATOR", "ADMINISTRATOR"):
            perms = level_perms.get(level_name, [])
            for entry in perms:
                try:
                    entry_id = int(entry)
                    if entry_id == member.id or entry_id in member_role_ids:
                        return True
                except (ValueError, TypeError):
                    continue

        return False

    # ------------------------------------------------------------------
    # Modmail Event Hooks & Discord logs Protection
    # ------------------------------------------------------------------

    @commands.Cog.listener()
    async def on_thread_ready(self, thread, creator, category, initial_message):
        """Auto-lock logs when a thread opens inside a locked category."""
        if category and str(category.id) in self.category_locks:
            roles = self.category_locks[str(category.id)]
            await self.db.logs.update_one(
                {"channel_id": str(thread.channel.id), "open": True},
                {"$set": {"allowed_roles": [str(r) for r in roles]}},
            )

    @commands.Cog.listener()
    async def on_guild_channel_update(self, before: discord.abc.GuildChannel, after: discord.abc.GuildChannel):
        """Auto-lock logs if a thread channel is moved into a locked category."""
        if not isinstance(after, discord.TextChannel):
            return
        if before.category_id == after.category_id:
            return

        cat_id = str(after.category_id) if after.category_id else None
        if cat_id and cat_id in self.category_locks:
            roles = self.category_locks[cat_id]
            await self.db.logs.update_one(
                {"channel_id": str(after.id), "open": True},
                {"$set": {"allowed_roles": [str(r) for r in roles]}},
            )

    def _hook_logs_command(self):
        """Wraps Modmail's built-in logs command to hide restricted ticket links in Discord."""
        logs_cmd = self.bot.get_command("logs")
        if not logs_cmd or self._original_logs_cmd:
            return

        self._original_logs_cmd = logs_cmd.callback

        async def wrapped_logs(ctx, *, user: discord.User = None):
            target = user or ctx.author
            cursor = self.db.logs.find({"recipient.id": str(target.id)}).sort("created_at", -1)
            docs = await cursor.to_list(length=50)

            if not docs:
                return await ctx.send(f"No logs found for `{target}`.")

            log_url = self._get_config_val("log_url", "").rstrip("/")
            lines = []
            hidden_count = 0

            for doc in docs:
                if self._can_member_view_log(ctx.author, doc):
                    key = doc.get("key", "unknown")
                    status = "Open" if doc.get("open") else "Closed"
                    lock_badge = " 🔒" if doc.get("allowed_roles") else ""
                    url = f"{log_url}/logs/{key}" if log_url else f"`{key}`"
                    lines.append(f"• [{key}]({url}) ({status}){lock_badge}")
                else:
                    hidden_count += 1

            embed = discord.Embed(
                title=f"Logs for {target}",
                description="\n".join(lines[:15]) or "*No accessible logs.*",
                color=self.bot.main_color,
            )
            if hidden_count:
                embed.set_footer(text=f"{hidden_count} restricted log(s) hidden due to role permissions.")
            await ctx.send(embed=embed)

        logs_cmd.callback = wrapped_logs

    def _unhook_logs_command(self):
        logs_cmd = self.bot.get_command("logs")
        if logs_cmd and self._original_logs_cmd:
            logs_cmd.callback = self._original_logs_cmd
            self._original_logs_cmd = None

    # ------------------------------------------------------------------
    # Setup Status & Staff Commands for Role Locking
    # ------------------------------------------------------------------

    @commands.command(name="logviewerconfig")
    @checks.has_permissions(PermissionLevel.ADMINISTRATOR)
    async def logviewer_config(self, ctx, key: str = None, *, value: str = None):
        """Set or view plugin settings: log_url, logviewer_port, oauth_client_secret."""
        valid_keys = {"log_url", "logviewer_port", "oauth_client_secret"}
        key_clean = key.lower().strip() if key else None

        if not key_clean:
            cur_url = self._get_config_val("log_url", "") or "*Not set*"
            cur_port = self._get_config_val("logviewer_port", "") or "*Not set (using host SERVER_PORT if available)*"
            cur_secret = "✅ Set" if self._get_config_val("oauth_client_secret") else "❌ Not set"
            return await ctx.send(
                "**Logviewer Config (`-logviewerconfig <key> <value>`)**\n"
                f"• `log_url`: `{cur_url}`\n"
                f"• `logviewer_port`: `{cur_port}`\n"
                f"• `oauth_client_secret`: {cur_secret}\n"
                "*Tip: Set `oauth_client_secret` in DMs so it isn't posted in public channels.*"
            )

        if key_clean not in valid_keys:
            return await ctx.send(f"Invalid key `{key}`. Valid keys: `log_url`, `logviewer_port`, `oauth_client_secret`.")

        if not value:
            return await ctx.send(f"Provide a value: `-logviewerconfig {key_clean} <value>`")

        cleaned_val = value.strip()
        if key_clean == "log_url":
            cleaned_val = cleaned_val.rstrip("/")
        elif key_clean == "logviewer_port":
            try:
                int(cleaned_val)
            except ValueError:
                return await ctx.send("`logviewer_port` must be a valid port number.")

        self.plugin_settings[key_clean] = cleaned_val
        await self._save_settings()

        if key_clean == "oauth_client_secret" and ctx.guild:
            try:
                await ctx.message.delete()
            except discord.HTTPException:
                pass

        display_val = "••••••••" if key_clean == "oauth_client_secret" else f"`{cleaned_val}`"
        await ctx.send(f"✅ Saved `{key_clean}` = {display_val}. Run `-plugins update` or restart the bot to apply.")

    @commands.command(name="logviewer")
    @checks.has_permissions(PermissionLevel.ADMINISTRATOR)
    async def logviewer_status(self, ctx):
        """Shows setup status and the exact Discord OAuth2 Redirect URI to copy-paste."""
        log_url = self._get_config_val("log_url", "").rstrip("/")
        secret_set = bool(self._get_config_val("oauth_client_secret"))
        port = self._get_config_val("logviewer_port", "")

        url_status = f"✅ `{log_url}`" if log_url else "❌ Missing — run `-logviewerconfig log_url https://your-domain.com`"
        secret_status = "✅ Configured" if secret_set else "❌ Missing — run `-logviewerconfig oauth_client_secret YOUR_SECRET` (in DMs!)"
        port_status = f"✅ `{port}`" if port else "❌ Missing — run `-logviewerconfig logviewer_port <your-host-port>`"
        callback_uri = f"`{log_url}/callback`" if log_url else "*Set `log_url` first to see your Callback URL*"

        embed = discord.Embed(
            title="Auth Logviewer Setup Status",
            color=discord.Color.green() if (log_url and secret_set and port) else discord.Color.orange(),
        )
        embed.add_field(name="1. Public URL (`log_url`)", value=url_status, inline=False)
        embed.add_field(name="2. OAuth2 Client Secret", value=secret_status, inline=False)
        embed.add_field(
            name="3. Discord Developer Portal Redirect URI",
            value=f"Paste this into **OAuth2 -> Redirects**:\n{callback_uri}",
            inline=False,
        )
        embed.add_field(name="4. Web Server Port (`logviewer_port`)", value=port_status, inline=False)
        embed.set_footer(text="After changing log_url or port, run: -plugins update or restart the bot")
        await ctx.send(embed=embed)

    @commands.command(name="locklog")
    @checks.has_permissions(PermissionLevel.MODERATOR)
    @checks.thread_only()
    async def lock_log(self, ctx, *roles: discord.Role):
        """Restrict the current ticket's web log to specific roles."""
        if not roles:
            return await ctx.send("Specify at least one role. Example: `-locklog @Ownership`")

        role_ids = [str(r.id) for r in roles]
        res = await self.db.logs.update_one(
            {"channel_id": str(ctx.channel.id), "open": True},
            {"$set": {"allowed_roles": role_ids}},
        )
        if res.matched_count == 0:
            return await ctx.send("Could not find an active log entry for this channel.")

        mentions = ", ".join(r.mention for r in roles)
        await ctx.send(f"🔒 This ticket's log is now restricted to: {mentions}")

    @commands.command(name="unlocklog")
    @checks.has_permissions(PermissionLevel.MODERATOR)
    @checks.thread_only()
    async def unlock_log(self, ctx):
        """Remove custom role restrictions from the current ticket's log."""
        await self.db.logs.update_one(
            {"channel_id": str(ctx.channel.id), "open": True},
            {"$unset": {"allowed_roles": ""}},
        )
        await ctx.send("🔓 Removed custom role restrictions from this ticket's log.")

    @commands.command(name="loglockcategory")
    @checks.has_permissions(PermissionLevel.ADMINISTRATOR)
    async def log_lock_category(self, ctx, category: discord.CategoryChannel, *roles: discord.Role):
        """Automatically restrict logs for any ticket opened in or moved to a category."""
        if not roles:
            return await ctx.send("Specify at least one role. Example: `-loglockcategory 123456789 @Ownership`")

        self.category_locks[str(category.id)] = [r.id for r in roles]
        await self._save_settings()
        mentions = ", ".join(r.mention for r in roles)
        await ctx.send(f"🔒 Tickets in **{category.name}** will now restrict logs to: {mentions}")

    @commands.command(name="logunlockcategory")
    @checks.has_permissions(PermissionLevel.ADMINISTRATOR)
    async def log_unlock_category(self, ctx, category: discord.CategoryChannel):
        """Remove automatic log restrictions from a category."""
        if str(category.id) in self.category_locks:
            del self.category_locks[str(category.id)]
            await self._save_settings()
            await ctx.send(f"🔓 Removed automatic log locks for **{category.name}**.")
        else:
            await ctx.send("That category does not have a log lock configured.")

    @commands.command(name="loglockcategories")
    @checks.has_permissions(PermissionLevel.MODERATOR)
    async def list_log_lock_categories(self, ctx):
        """List all categories with automatic role-locked logs."""
        if not self.category_locks:
            return await ctx.send("No categories currently have automatic log locks.")

        lines = []
        for cat_id, role_ids in self.category_locks.items():
            cat = ctx.guild.get_channel(int(cat_id))
            cat_name = cat.name if cat else f"Deleted Category ({cat_id})"
            roles_str = ", ".join(f"<@&{rid}>" for rid in role_ids)
            lines.append(f"• **{cat_name}** (`{cat_id}`): {roles_str}")

        await ctx.send("\n".join(lines))

    @commands.command(name="logviewerroles")
    @checks.has_permissions(PermissionLevel.ADMINISTRATOR)
    async def set_base_viewer_roles(self, ctx, *roles: discord.Role):
        """Set explicit base roles allowed to view unlocked logs (leave empty to use Modmail staff perms)."""
        self.base_viewer_roles = [r.id for r in roles]
        await self._save_settings()
        if roles:
            await ctx.send(f"Base logviewer access set to: {', '.join(r.mention for r in roles)}")
        else:
            await ctx.send("Base logviewer access reset to default Modmail staff permissions.")

    # ------------------------------------------------------------------
    # Embedded Web Server & Discord OAuth2
    # ------------------------------------------------------------------

    async def _start_webserver(self):
        try:
            await self.bot.wait_until_ready()

            port_str = self._get_config_val("logviewer_port", "")
            if not port_str:
                logger.warning(
                    "AuthLogviewer web server not started: no port configured. "
                    "Set one with `-logviewerconfig logviewer_port <port>` or via SERVER_PORT."
                )
                return

            port = int(port_str)
            host = self._get_config_val("logviewer_host", "0.0.0.0")

            app = web.Application()
            setup_session(app, EncryptedCookieStorage(self.fernet_key, cookie_name="modmail_auth"))

            app.router.add_get("/", self.handle_index)
            app.router.add_get("/login", self.handle_login)
            app.router.add_get("/callback", self.handle_callback)
            app.router.add_get("/logout", self.handle_logout)
            app.router.add_get("/logs/{key}", self.handle_view_log)

            self.runner = web.AppRunner(app)
            await self.runner.setup()
            self.site = web.TCPSite(self.runner, host, port)
            await self.site.start()
            logger.info(f"AuthLogviewer listening on http://{host}:{port}")
        except Exception:
            logger.exception("AuthLogviewer failed to start web server")
            raise

    def _get_redirect_uri(self, request: web.Request) -> str:
        log_url = self._get_config_val("log_url", "").rstrip("/")
        if log_url:
            return f"{log_url}/callback"
        proto = request.headers.get("X-Forwarded-Proto", request.scheme)
        return f"{proto}://{request.host}/callback"

    async def _get_authenticated_member(self, request: web.Request) -> Optional[discord.Member]:
        session = await get_session(request)
        user_id = session.get("user_id")
        if not user_id or not self.bot.guild:
            return None
        return self.bot.guild.get_member(int(user_id))

    async def handle_login(self, request: web.Request) -> web.Response:
        session = await get_session(request)
        next_url = request.query.get("next", "/")
        if next_url.startswith("/"):
            session["next"] = next_url

        client_id = str(self.bot.user.id)
        params = {
            "client_id": client_id,
            "redirect_uri": self._get_redirect_uri(request),
            "response_type": "code",
            "scope": "identify",
        }
        raise web.HTTPFound(f"{DISCORD_OAUTH_AUTHORIZE}?{urlencode(params)}")

    async def handle_callback(self, request: web.Request) -> web.Response:
        code = request.query.get("code")
        if not code:
            return web.Response(text="Missing OAuth2 code.", status=400)

        client_secret = self._get_config_val("oauth_client_secret")
        if not client_secret:
            return web.Response(
                text="Bot owner has not configured oauth_client_secret yet.",
                status=500,
            )

        data = {
            "client_id": str(self.bot.user.id),
            "client_secret": client_secret,
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self._get_redirect_uri(request),
        }

        async with self.bot.session.post(DISCORD_OAUTH_TOKEN, data=data) as resp:
            if resp.status != 200:
                err = await resp.text()
                logger.error(f"OAuth2 token exchange failed: {err}")
                return web.Response(text="Discord OAuth2 authentication failed.", status=401)
            token_data = await resp.json()

        access_token = token_data.get("access_token")
        headers = {"Authorization": f"Bearer {access_token}"}
        async with self.bot.session.get(f"{DISCORD_API_BASE}/users/@me", headers=headers) as resp:
            if resp.status != 200:
                return web.Response(text="Failed to fetch Discord profile.", status=401)
            user_data = await resp.json()

        session = await get_session(request)
        session["user_id"] = str(user_data["id"])
        session["username"] = user_data.get("username", "Staff")

        next_url = session.pop("next", "/")
        raise web.HTTPFound(next_url)

    async def handle_logout(self, request: web.Request) -> web.Response:
        session = await get_session(request)
        session.clear()
        return self._render_page("Logged Out", "<p>You have been logged out. <a href='/login'>Log in again</a></p>")

    async def handle_index(self, request: web.Request) -> web.Response:
        member = await self._get_authenticated_member(request)
        if not member:
            raise web.HTTPFound("/login?next=/")

        cursor = self.db.logs.find({}).sort("created_at", -1).limit(100)
        docs = await cursor.to_list(length=100)

        rows = []
        for doc in docs:
            if not self._can_member_view_log(member, doc):
                continue
            key = html.escape(doc.get("key", ""))
            recipient = doc.get("recipient", {})
            rec_name = html.escape(f"{recipient.get('name', 'Unknown')} ({recipient.get('id', '')})")
            status = "🟢 Open" if doc.get("open") else "⚪ Closed"
            lock_tag = "<span class='badge'>🔒 Role Restricted</span>" if doc.get("allowed_roles") else ""
            created = html.escape(str(doc.get("created_at", ""))[:19])
            rows.append(
                f"<tr><td><a href='/logs/{key}'>{key}</a> {lock_tag}</td>"
                f"<td>{rec_name}</td><td>{status}</td><td>{created}</td></tr>"
            )

        table_html = (
            "<table><thead><tr><th>Log Key</th><th>User</th><th>Status</th><th>Created</th></tr></thead>"
            f"<tbody>{''.join(rows) or '<tr><td colspan=4>No accessible logs found.</td></tr>'}</tbody></table>"
        )
        return self._render_page(
            f"Modmail Logs — {html.escape(self.bot.guild.name)}",
            f"<div class='topbar'><span>Signed in as <b>{html.escape(str(member))}</b></span>"
            f"<a href='/logout'>Logout</a></div>{table_html}",
        )

    async def handle_view_log(self, request: web.Request) -> web.Response:
        key = request.match_info["key"]
        member = await self._get_authenticated_member(request)
        if not member:
            raise web.HTTPFound(f"/login?next=/logs/{key}")

        log_doc = await self.db.logs.find_one({"key": key})
        if not log_doc:
            return self._render_page("404 Not Found", "<p>That ticket log does not exist.</p>", status=404)

        if not self._can_member_view_log(member, log_doc):
            return self._render_page(
                "403 Access Denied",
                "<h2>🔒 Restricted Ticket Log</h2>"
                "<p>You do not have the required Discord role to view this ticket transcript.</p>"
                "<p><a href='/'>← Back to accessible logs</a></p>",
                status=403,
            )

        recipient = log_doc.get("recipient", {})
        rec_label = html.escape(f"{recipient.get('name', 'Unknown')} ({recipient.get('id', '')})")
        messages = log_doc.get("messages", [])

        msg_blocks = []
        for msg in messages:
            author = msg.get("author", {})
            author_name = html.escape(author.get("name", "Unknown"))
            is_mod = author.get("mod", False)
            msg_type = msg.get("type", "thread_message")
            content = html.escape(msg.get("content", "")).replace("\n", "<br>")
            ts = html.escape(str(msg.get("timestamp", ""))[:19])

            role_class = "internal" if msg_type == "internal" else ("staff" if is_mod else "user")
            tag = "Internal Note" if msg_type == "internal" else ("Staff" if is_mod else "Recipient")

            attachments_html = ""
            for att in msg.get("attachments", []):
                url = html.escape(att.get("url", ""))
                fname = html.escape(att.get("filename", "attachment"))
                attachments_html += f"<div class='att'>📎 <a href='{url}' target='_blank'>{fname}</a></div>"

            msg_blocks.append(
                f"<div class='msg {role_class}'>"
                f"<div class='meta'><b>{author_name}</b> <span class='tag'>{tag}</span> <span class='ts'>{ts}</span></div>"
                f"<div class='body'>{content}{attachments_html}</div></div>"
            )

        header = (
            f"<div class='topbar'><a href='/'>← All Logs</a>"
            f"<span>Ticket <b>{html.escape(key)}</b> • Recipient: <b>{rec_label}</b></span>"
            f"<a href='/logout'>Logout</a></div>"
        )
        return self._render_page(f"Ticket {key}", header + "".join(msg_blocks))

    def _render_page(self, title: str, body_html: str, status: int = 200) -> web.Response:
        page = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{html.escape(title)}</title>
<style>
  body {{ background: #1e1f22; color: #dbdee1; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; margin: 0; padding: 24px; }}
  .container {{ max-width: 920px; margin: 0 auto; }}
  .topbar {{ display: flex; justify-content: space-between; align-items: center; background: #2b2d31; padding: 12px 16px; border-radius: 8px; margin-bottom: 20px; }}
  a {{ color: #5865f2; text-decoration: none; }}
  a:hover {{ text-decoration: underline; }}
  table {{ width: 100%; border-collapse: collapse; background: #2b2d31; border-radius: 8px; overflow: hidden; }}
  th, td {{ padding: 12px 16px; text-align: left; border-bottom: 1px solid #3f4147; }}
  th {{ background: #232428; color: #b5bac1; font-size: 0.85rem; text-transform: uppercase; }}
  .badge {{ background: #da373c; color: #fff; font-size: 0.75rem; padding: 2px 6px; border-radius: 4px; margin-left: 6px; }}
  .msg {{ background: #2b2d31; padding: 12px 16px; border-radius: 8px; margin-bottom: 10px; border-left: 4px solid #5865f2; }}
  .msg.user {{ border-left-color: #23a559; }}
  .msg.internal {{ border-left-color: #f0b232; background: #2f2d28; }}
  .meta {{ font-size: 0.85rem; margin-bottom: 6px; color: #b5bac1; }}
  .tag {{ background: #3f4147; padding: 1px 6px; border-radius: 4px; font-size: 0.75rem; margin: 0 6px; }}
  .body {{ line-height: 1.45; word-wrap: break-word; }}
  .att {{ margin-top: 8px; font-size: 0.9rem; }}
</style>
</head>
<body><div class="container">{body_html}</div></body>
</html>"""
        return web.Response(text=page, content_type="text/html", status=status)


async def setup(bot):
    await bot.add_cog(AuthLogviewer(bot))
