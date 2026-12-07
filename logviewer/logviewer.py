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

    def render_page(
        self, title: str, body_html: str, user: dict | None = None, status: int = 200
    ) -> web.Response:
        esc_title = html.escape(title)
        if user:
            username = html.escape(user.get("global_name") or user.get("username") or "Staff")
            uid = html.escape(str(user.get("id", "")))
            nav_right = (
                f'<div class="user-pill">'
                f'<span class="dot"></span>'
                f"<span>{username}</span>"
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
          el.style.display = hay.includes(q) ?
