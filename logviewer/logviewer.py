import html
import os
import secrets
from urllib.parse import urlencode

import aiohttp
from aiohttp import web
from discord.ext import commands


class CustomLogviewer(commands.Cog):
    BRAND_ORANGE = "#FB5204"
    BRAND_ORANGE_HOVER = "#e04800"

    def __init__(self, bot):
        self.bot = bot
        self.db = bot.api.db
        self.config_coll = self.db["custom_logviewer_config"]
        self.logs_coll = self.db["logs"]

        self.client_id = os.getenv("OAUTH2_CLIENT_ID", "")
        self.client_secret = os.getenv("OAUTH2_CLIENT_SECRET", "")
        self.base_url = os.getenv(
            "LOG_URL", "https://gokartingxtreme.apps.bot-hosting.cloud"
        ).rstrip("/")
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
        app.router.add_get("/logout", self.handle_logout)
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

    def extract_log_title(self, log_doc):
        for key in ("title", "subject", "channel_name", "recipient_name"):
            val = log_doc.get(key)
            if val and str(val).strip():
                return str(val).strip()
        recipient = log_doc.get("recipient")
        if isinstance(recipient, dict):
            name = recipient.get("name") or recipient.get("username")
            if name:
                return f"Ticket — {name}"
        return f"Log #{log_doc.get('_id')}"

    async def can_view_log(self, discord_user_id: int, log_doc: dict) -> bool:
        cfg = await self.get_config()
        guild_id_raw = os.getenv("GUILD_ID")
        guild = (
            self.bot.get_guild(int(guild_id_raw))
            if guild_id_raw and guild_id_raw.isdigit()
            else None
        )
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

    def render_page(self, title: str, body_html: str, user: dict | None = None, status: int = 200) -> web.Response:
        esc_title = html.escape(title)
        if user:
            username = html.escape(user.get("global_name") or user.get("username") or "Staff")
            uid = html.escape(str(user.get("id", "")))
            nav_right = (
                f'<div class="user-pill">'
                f'<span class="dot"></span>'
                f'<span>{username}</span>'
                f'<span class="uid">({uid})</span>'
                f'<a class="ghost-btn" href="/logout">Logout</a>'
                f"</div>"
            )
        else:
            nav_right = '<a class="btn btn-sm" href="/login">Login with Discord</a>'

        page = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{esc_title} — GKX Modmail</title>
  <style>
    :root {{
      --bg: #121316;
      --surface: #1a1c21;
      --surface-2: #22252c;
      --border: #2e323c;
      --text: #f4f5f7;
      --muted: #9ea4b0;
      --accent: {self.BRAND_ORANGE};
      --accent-hover: {self.BRAND_ORANGE_HOVER};
      --accent-soft: rgba(251, 82, 4, 0.14);
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: Inter, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.5;
    }}
    .topbar {{
      position: sticky;
      top: 0;
      z-index: 10;
      background: rgba(20, 22, 27, 0.92);
      backdrop-filter: blur(10px);
      border-bottom: 1px solid var(--border);
      border-top: 3px solid var(--accent);
    }}
    .topbar-inner {{
      max-width: 980px;
      margin: 0 auto;
      padding: 12px 20px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
    }}
    .brand {{
      display: flex;
      align-items: center;
      gap: 10px;
      text-decoration: none;
      color: var(--text);
      font-weight: 800;
      letter-spacing: 0.02em;
    }}
    .brand-badge {{
      background: var(--accent);
      color: #ffffff;
      font-weight: 900;
      font-size: 0.85rem;
      padding: 4px 9px;
      border-radius: 6px;
      text-transform: uppercase;
    }}
    .user-pill {{
      display: flex;
      align-items: center;
      gap: 8px;
      background: var(--surface-2);
      border: 1px solid var(--border);
      padding: 5px 10px;
      border-radius: 999px;
      font-size: 0.85rem;
    }}
    .dot {{
      width: 8px;
      height: 8px;
      border-radius: 50%;
      background: var(--accent);
    }}
    .uid {{ color: var(--muted); font-size: 0.78rem; }}
    .container {{
      max-width: 980px;
      margin: 28px auto;
      padding: 0 20px 48px;
    }}
    .card {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 22px;
      box-shadow: 0 10px 30px rgba(0, 0, 0, 0.35);
    }}
    .hero {{
      text-align: center;
      padding: 28px 16px;
    }}
    .hero h1 {{
      margin: 0 0 10px;
      font-size: 1.8rem;
    }}
    .hero p {{
      margin: 0 auto 22px;
      max-width: 520px;
      color: var(--muted);
    }}
    .btn {{
      display: inline-block;
      background: var(--accent);
      color: #ffffff;
      text-decoration: none;
      font-weight: 700;
      padding: 10px 18px;
      border-radius: 8px;
      border: none;
      cursor: pointer;
      transition: background 0.15s ease, transform 0.1s ease;
    }}
    .btn:hover {{
      background: var(--accent-hover);
      transform: translateY(-1px);
    }}
    .btn-sm {{
      padding: 6px 12px;
      font-size: 0.84rem;
    }}
    .ghost-btn {{
      color: var(--muted);
      text-decoration: none;
      font-size: 0.8rem;
      padding: 2px 8px;
      border-radius: 6px;
      border: 1px solid var(--border);
    }}
    .ghost-btn:hover {{
      color: var(--text);
      border-color: var(--accent);
    }}
    .toolbar {{
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      margin-bottom: 18px;
    }}
    .toolbar h2 {{
      margin: 0;
      font-size: 1.25rem;
    }}
    .search-input {{
      width: 100%;
      max-width: 320px;
      background: var(--surface-2);
      border: 1px solid var(--border);
      color: var(--text);
      padding: 9px 12px;
      border-radius: 8px;
      font-size: 0.9rem;
      outline: none;
    }}
    .search-input:focus {{
      border-color: var(--accent);
      box-shadow: 0 0 0 3px var(--accent-soft);
    }}
    .log-list {{
      display: flex;
      flex-direction: column;
      gap: 10px;
    }}
    .log-item {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      background: var(--surface-2);
      border: 1px solid var(--border);
      border-left: 4px solid var(--accent);
      border-radius: 8px;
      padding: 12px 16px;
      text-decoration: none;
      color: var(--text);
      transition: border-color 0.15s ease, background 0.15s ease;
    }}
    .log-item:hover {{
      background: #272a33;
      border-color: var(--accent);
    }}
    .log-title {{
      font-weight: 700;
      font-size: 0.98rem;
    }}
    .log-meta {{
      font-size: 0.8rem;
      color: var(--muted);
    }}
    .cat-tag {{
      background: var(--accent-soft);
      color: #ff8c57;
      border: 1px solid rgba(251, 82, 4, 0.35);
      padding: 3px 9px;
      border-radius: 999px;
      font-size: 0.76rem;
      font-weight: 600;
      white-space: nowrap;
    }}
    .back-link {{
      display: inline-block;
      margin-bottom: 14px;
      color: var(--muted);
      text-decoration: none;
      font-size: 0.9rem;
    }}
    .back-link:hover {{ color: var(--accent); }}
    .msg-list {{
      display: flex;
      flex-direction: column;
      gap: 10px;
      margin-top: 16px;
    }}
    .msg-box {{
      background: var(--surface-2);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 12px 14px;
    }}
    .msg-box.staff {{
      border-left: 3px solid var(--accent);
    }}
    .msg-head {{
      display: flex;
      align-items: center;
      gap: 8px;
      margin-bottom: 4px;
      font-size: 0.88rem;
    }}
    .msg-author {{
      font-weight: 700;
      color: #ffffff;
    }}
    .staff-badge {{
      background: var(--accent);
      color: #fff;
      font-size: 0.68rem;
      font-weight: 800;
      padding: 1px 6px;
      border-radius: 4px;
      text-transform: uppercase;
    }}
    .msg-time {{
      color: var(--muted);
      font-size: 0.76rem;
      margin-left: auto;
    }}
    .msg-body {{
      color: var(--text);
      white-space: pre-wrap;
      word-break: break-word;
    }}
    .empty {{
      color: var(--muted);
      padding: 16px 0;
    }}
  </style>
</head>
<body>
  <header class="topbar">
    <div class="topbar-inner">
      <a class="brand" href="/">
        <span class="brand-badge">GKX</span>
        <span>Modmail Logviewer</span>
      </a>
      {nav_right}
    </div>
  </header>
  <main class="container">
    <div class="card">
      {body_html}
    </div>
  </main>
  <script>
    const search = document.getElementById("logSearch");
    if (search) {{
      search.addEventListener("input", () => {{
        const q = search.value.toLowerCase().trim();
        document.querySelectorAll(".log-item").forEach((el) => {{
          const hay = (el.dataset.search || "").toLowerCase();
          el.style.display = hay.includes(q) ? "" : "none";
        }});
      }});
    }}
  </script>
</body>
</html>"""
        return web.Response(text=page, content_type="text/html", status=status)

    async def handle_index(self, request):
        user = self.get_session_user(request)
        if not user:
            body = """
            <div class="hero">
              <div class="cat-tag" style="display:inline-block;margin-bottom:12px;">GKX Staff Portal</div>
              <h1>Modmail Ticket Logs</h1>
              <p>Sign in with your Discord account to browse ticket transcripts and view logs for categories you have access to.</p>
              <a class="btn" href="/login">Login with Discord</a>
            </div>
            """
            return self.render_page("Login", body, user=None)

        uid = int(user["id"])
        cursor = self.logs_coll.find().sort("_id", -1).limit(50)
        items = []
        async for log_doc in cursor:
            if await self.can_view_log(uid, log_doc):
                lid = str(log_doc.get("_id"))
                title = self.extract_log_title(log_doc)
                cat = self.extract_category_key(log_doc) or "General"
                search_text = f"{lid} {title} {cat}"
                items.append(
                    f'<a class="log-item" href="/logs/{html.escape(lid)}" data-search="{html.escape(search_text)}">'
                    f"<div>"
                    f'<div class="log-title">{html.escape(title)}</div>'
                    f'<div class="log-meta">ID: {html.escape(lid)}</div>'
                    f"</div>"
                    f'<span class="cat-tag">{html.escape(cat)}</span>'
                    f"</a>"
                )

        list_html = (
            '<div class="log-list">' + "".join(items) + "</div>"
            if items
            else '<p class="empty">No accessible logs found for your account.</p>'
        )
        body = (
            '<div class="toolbar">'
            "<h2>Recent Accessible Logs</h2>"
            '<input id="logSearch" class="search-input" type="search" placeholder="Search log ID, title, or category...">'
            "</div>"
            + list_html
        )
        return self.render_page("Logs", body, user=user)

    async def handle_login(self, request):
        redirect_uri = f"{self.base_url}/callback"
        params = urlencode(
            {
                "client_id": self.client_id,
                "response_type": "code",
                "scope": "identify",
                "redirect_uri": redirect_uri,
            }
        )
        raise web.HTTPFound(f"https://discord.com/oauth2/authorize?{params}")

    async def handle_logout(self, request):
        token = request.cookies.get("lv_session")
        if token:
            self.sessions.pop(token, None)
        response = web.HTTPFound("/")
        response.del_cookie("lv_session")
        raise response

    async def handle_callback(self, request):
        code = request.query.get("code")
        if not code:
            return self.render_page("Error", "<h2>Missing OAuth Code</h2><p>No authorization code was returned by Discord.</p>", status=400)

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
                return self.render_page("Error", "<h2>OAuth Token Exchange Failed</h2><p>Check OAUTH2_CLIENT_ID, OAUTH2_CLIENT_SECRET, and your redirect URL.</p>", status=400)
            token_data = await resp.json()

        headers = {"Authorization": f"Bearer {token_data['access_token']}"}
        async with self.http_session.get("https://discord.com/api/users/@me", headers=headers) as resp:
            if resp.status != 200:
                return self.render_page("Error", "<h2>Discord User Fetch Failed</h2><p>Unable to load your Discord profile.</p>", status=400)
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
            return self.render_page("Not Found", f'<h2>Log Not Found</h2><p>No ticket log matched ID <code>{html.escape(log_id)}</code>.</p><a class="btn btn-sm" href="/">Back to Logs</a>', user=user, status=404)

        if not await self.can_view_log(int(user["id"]), log_doc):
            return self.render_page("Access Denied", "<h2>Access Denied</h2><p>You do not have permission to view ticket logs in this category.</p><a class="btn btn-sm" href="/">Back to Logs</a>", user=user, status=403)

        title = self.extract_log_title(log_doc)
        cat = self.extract_category_key(log_doc) or "General"
        messages = log_doc.get("messages", [])
        msg_cards = []

        for m in messages:
            author_obj = m.get("author") or {}
            author = html.escape(str(author_obj.get("name") or author_obj.get("username") or "Unknown"))
            is_staff = bool(m.get("type") == "thread_message" or author_obj.get("mod") or author_obj.get("staff"))
            timestamp = html.escape(str(m.get("timestamp") or ""))
            content = html.escape(str(m.get("content") or ""))

            attachments = m.get("attachments") or []
            att_html = ""
            if attachments:
                links = []
                for att in attachments:
                    url = att.get("url") if isinstance(att, dict) else str(att)
                    if url:
                        safe_url = html.escape(url)
                        links.append(f'<div><a href="{safe_url}" target="_blank" rel="noopener">Attachment: {safe_url}</a></div>')
                att_html = "".join(links)

            staff_badge = '<span class="staff-badge">Staff</span>' if is_staff else ""
            time_span = f'<span class="msg-time">{timestamp}</span>' if timestamp else ""
            staff_cls = " staff" if is_staff else ""

            msg_cards.append(
                f'<div class="msg-box{staff_cls}">'
                f'<div class="msg-head"><span class="msg-author">{author}</span>{staff_badge}{time_span}</div>'
                f'<div class="msg-body">{content}</div>'
                f"{att_html}"
                f"</div>"
            )

        body = (
            '<a class="back-link" href="/">← Back to logs</a>'
            '<div class="toolbar">'
            f"<div><h2>{html.escape(title)}</h2><div class=\"log-meta\">Log ID: {html.escape(log_id)}</div></div>"
            f'<span class="cat-tag">{html.escape(cat)}</span>'
            "</div>"
            + (
                '<div class="msg-list">' + "".join(msg_cards) + "</div>"
                if msg_cards
                else '<p class="empty">No messages recorded in this log.</p>'
            )
        )
        return self.render_page(title, body, user=user)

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
