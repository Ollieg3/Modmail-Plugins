from datetime import datetime, timezone
import html
import os
import re
import secrets
from urllib.parse import urlencode

import aiohttp
from aiohttp import web
from discord.ext import commands


DEFAULT_ACCENT = "#FB5204"
DEFAULT_SITE_NAME = "Logviewer"
DEFAULT_BADGE = "LOGS"
HEX_COLOR_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")

BASE_CSS = """
:root {
  --bg: #121316;
  --surface: #1a1c21;
  --surface-2: #22252c;
  --border: #2e323c;
  --text: #f4f5f7;
  --muted: #9ea4b0;
  --accent: #FB5204;
  --accent-hover: #e04800;
  --accent-soft: rgba(251, 82, 4, 0.14);
  --internal-bg: rgba(251, 191, 36, 0.08);
  --internal-border: rgba(251, 191, 36, 0.35);
  --internal-badge: #d97706;
}
* { box-sizing: border-box; }
body {
  margin: 0;
  font-family: Inter, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  background: var(--bg);
  color: var(--text);
  line-height: 1.5;
}
.topbar {
  position: sticky;
  top: 0;
  z-index: 10;
  background: rgba(20, 22, 27, 0.92);
  backdrop-filter: blur(10px);
  border-bottom: 1px solid var(--border);
  border-top: 3px solid var(--accent);
}
.topbar-inner {
  max-width: 980px;
  margin: 0 auto;
  padding: 12px 20px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}
.brand {
  display: flex;
  align-items: center;
  gap: 10px;
  text-decoration: none;
  color: var(--text);
  font-weight: 800;
  letter-spacing: 0.02em;
}
.brand-badge {
  background: var(--accent);
  color: #ffffff;
  font-weight: 900;
  font-size: 0.85rem;
  padding: 4px 9px;
  border-radius: 6px;
  text-transform: uppercase;
}
.brand-logo {
  width: 28px;
  height: 28px;
  border-radius: 6px;
  object-fit: cover;
  border: 1px solid var(--border);
}
.user-pill {
  display: flex;
  align-items: center;
  gap: 8px;
  background: var(--surface-2);
  border: 1px solid var(--border);
  padding: 5px 10px;
  border-radius: 999px;
  font-size: 0.85rem;
}
.user-link {
  color: var(--text);
  text-decoration: none;
  font-weight: 600;
}
.user-link:hover { color: var(--accent); }
.dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: var(--accent);
}
.container {
  max-width: 980px;
  margin: 28px auto;
  padding: 0 20px 48px;
}
.card {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 12px;
  padding: 22px;
  box-shadow: 0 10px 30px rgba(0, 0, 0, 0.35);
}
.hero {
  text-align: center;
  padding: 28px 16px;
}
.hero h1 {
  margin: 0 0 10px;
  font-size: 1.8rem;
}
.hero p {
  margin: 0 auto 22px;
  max-width: 520px;
  color: var(--muted);
}
.btn {
  display: inline-block;
  background: var(--accent);
  color: #ffffff;
  text-decoration: none;
  font-weight: 700;
  padding: 10px 18px;
  border-radius: 8px;
  border: none;
  cursor: pointer;
}
.btn:hover { background: var(--accent-hover); }
.btn-sm { padding: 6px 12px; font-size: 0.84rem; }
.ghost-btn {
  color: var(--muted);
  text-decoration: none;
  font-size: 0.8rem;
  padding: 2px 8px;
  border-radius: 6px;
  border: 1px solid var(--border);
}
.ghost-btn:hover { color: var(--text); border-color: var(--accent); }
.toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 14px;
}
.toolbar h2 { margin: 0; font-size: 1.25rem; }
.stats-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(170px, 1fr));
  gap: 12px;
  margin-bottom: 18px;
}
.stat-box {
  background: var(--surface-2);
  border: 1px solid var(--border);
  border-top: 3px solid var(--accent);
  border-radius: 10px;
  padding: 14px 16px;
}
.stat-label {
  font-size: 0.78rem;
  color: var(--muted);
  text-transform: uppercase;
  letter-spacing: 0.04em;
  font-weight: 700;
}
.stat-value {
  font-size: 1.5rem;
  font-weight: 800;
  color: var(--text);
  margin-top: 2px;
}
.profile-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 12px;
  padding-bottom: 16px;
  margin-bottom: 18px;
  border-bottom: 1px solid var(--border);
}
.profile-name {
  margin: 0;
  font-size: 1.45rem;
}
.transcript-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px;
  background: var(--surface-2);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 10px 14px;
  margin-top: 12px;
}
.toggle-label {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  font-size: 0.88rem;
  font-weight: 600;
  color: var(--text);
  cursor: pointer;
  user-select: none;
}
.toggle-label input {
  accent-color: var(--accent);
  width: 16px;
  height: 16px;
  cursor: pointer;
}
.search-input {
  width: 100%;
  max-width: 320px;
  background: var(--surface-2);
  border: 1px solid var(--border);
  color: var(--text);
  padding: 9px 12px;
  border-radius: 8px;
  font-size: 0.9rem;
  outline: none;
}
.search-input:focus {
  border-color: var(--accent);
  box-shadow: 0 0 0 3px var(--accent-soft);
}
.log-list { display: flex; flex-direction: column; gap: 10px; }
.log-item {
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
}
.log-item:hover { background: #272a33; border-color: var(--accent); }
.log-title { font-weight: 700; font-size: 0.98rem; }
.log-meta { font-size: 0.8rem; color: var(--muted); }
.cat-tag {
  background: var(--accent-soft);
  color: var(--accent);
  border: 1px solid var(--accent);
  padding: 3px 9px;
  border-radius: 999px;
  font-size: 0.76rem;
  font-weight: 600;
  white-space: nowrap;
}
.back-link {
  display: inline-block;
  margin-bottom: 14px;
  color: var(--muted);
  text-decoration: none;
  font-size: 0.9rem;
}
.back-link:hover { color: var(--accent); }
.msg-list { display: flex; flex-direction: column; gap: 10px; margin-top: 12px; }
.msg-box {
  background: var(--surface-2);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 12px 14px;
}
.msg-box.staff { border-left: 3px solid var(--accent); }
.msg-box.internal {
  background: var(--internal-bg);
  border-color: var(--internal-border);
  border-left: 3px solid var(--internal-badge);
}
.msg-box.hidden-internal { display: none; }
.msg-head {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 4px;
  font-size: 0.88rem;
}
.msg-author { font-weight: 700; color: #ffffff; }
.staff-badge {
  background: var(--accent);
  color: #fff;
  font-size: 0.68rem;
  font-weight: 800;
  padding: 1px 6px;
  border-radius: 4px;
  text-transform: uppercase;
}
.internal-badge {
  background: var(--internal-badge);
  color: #121316;
  font-size: 0.68rem;
  font-weight: 800;
  padding: 1px 6px;
  border-radius: 4px;
  text-transform: uppercase;
}
.msg-time { color: var(--muted); font-size: 0.76rem; margin-left: auto; }
.msg-body { color: var(--text); white-space: pre-wrap; word-break: break-word; }
.empty { color: var(--muted); padding: 16px 0; }
"""

PAGE_SCRIPT = """
const search = document.getElementById("logSearch");
if (search) {
  search.addEventListener("input", () => {
    const q = search.value.toLowerCase().trim();
    document.querySelectorAll(".log-item").forEach((el) => {
      const hay = (el.dataset.search || "").toLowerCase();
      el.style.display = hay.includes(q) ? "" : "none";
    });
  });
}

const internalToggle = document.getElementById("toggleInternal");
if (internalToggle) {
  const applyInternalState = () => {
    const show = internalToggle.checked;
    document.querySelectorAll(".msg-box.internal").forEach((el) => {
      el.classList.toggle("hidden-internal", !show);
    });
  };
  internalToggle.addEventListener("change", applyInternalState);
  applyInternalState();
}
"""


def normalize_hex_color(raw: str) -> str | None:
    val = raw.strip()
    if not val.startswith("#"):
        val = f"#{val}"
    if not HEX_COLOR_RE.match(val):
        return None
    if len(val) == 4:
        val = "#" + "".join(ch * 2 for ch in val[1:])
    return val.upper()


def darken_hex(hex_color: str, factor: float = 0.86) -> str:
    r = max(0, min(255, int(int(hex_color[1:3], 16) * factor)))
    g = max(0, min(255, int(int(hex_color[3:5], 16) * factor)))
    b = max(0, min(255, int(int(hex_color[5:7], 16) * factor)))
    return f"#{r:02x}{g:02x}{b:02x}"


def hex_to_rgba(hex_color: str, alpha: float = 0.14) -> str:
    r = int(hex_color[1:3], 16)
    g = int(hex_color[3:5], 16)
    b = int(hex_color[5:7], 16)
    return f"rgba({r}, {g}, {b}, {alpha})"


def format_short_timestamp(raw_ts) -> str:
    if raw_ts is None or raw_ts == "":
        return ""
    dt = None
    if isinstance(raw_ts, datetime):
        dt = raw_ts
    elif isinstance(raw_ts, (int, float)):
        ts_val = float(raw_ts)
        if ts_val > 1e12:
            ts_val /= 1000.0
        try:
            dt = datetime.fromtimestamp(ts_val, tz=timezone.utc)
        except Exception:
            return str(raw_ts)
    else:
        s = str(raw_ts).strip()
        if not s:
            return ""
        try:
            iso_s = s.replace("Z", "+00:00")
            dt = datetime.fromisoformat(iso_s)
        except ValueError:
            m = re.search(r"(\d{4}-\d{2}-\d{2})[T\s]+(\d{2}:\d{2})", s)
            if m:
                try:
                    dt = datetime.fromisoformat(f"{m.group(1)}T{m.group(2)}")
                except ValueError:
                    return f"{m.group(1)} {m.group(2)}"
            return s

    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc)
    return dt.strftime("%b %d %H:%M")


def extract_recipient_id(log_doc: dict) -> str | None:
    for key in ("recipient_id", "user_id", "opener_id"):
        val = log_doc.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    recipient = log_doc.get("recipient")
    if isinstance(recipient, dict):
        val = recipient.get("id") or recipient.get("_id")
        if val is not None and str(val).strip():
            return str(val).strip()
    return None


class CustomLogviewer(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.db = bot.api.db
        self.config_coll = self.db["custom_logviewer_config"]
        self.logs_coll = self.db["logs"]

        self.client_id = os.getenv("OAUTH2_CLIENT_ID", "")
        self.client_secret = os.getenv("OAUTH2_CLIENT_SECRET", "")
        self.base_url = os.getenv("LOG_URL", "http://localhost:8080").rstrip("/")
        self.default_site_name = (
            os.getenv("LOGVIEWER_SITE_NAME", DEFAULT_SITE_NAME).strip() or DEFAULT_SITE_NAME
        )
        self.default_badge = (
            os.getenv("LOGVIEWER_BADGE", DEFAULT_BADGE).strip()[:8] or DEFAULT_BADGE
        )
        self.port = int(os.getenv("SERVER_PORT", "8080"))
        self.secret = os.getenv("LOGVIEWER_SESSION_SECRET") or secrets.token_urlsafe(32)

        self.sessions = {}
        self.oauth_states = {}
        self.runner = None
        self.site = None
        self.http_session = None

    async def cog_load(self):
        self.http_session = aiohttp.ClientSession()
        app = web.Application()
        app.router.add_get("/", self.handle_index)
        app.router.add_get("/profile", self.handle_profile)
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

    def _safe_next_path(self, candidate: str | None) -> str:
        if not candidate:
            return "/"
        path = candidate.strip()
        if path.startswith("/") and not path.startswith("//"):
            return path
        return "/"

    async def get_config(self):
        doc = await self.config_coll.find_one({"_id": "settings"})
        return doc or {
            "_id": "settings",
            "allowed_roles": [],
            "allowed_users": [],
            "exec_roles": [],
            "category_locks": {},
            "accent_color": DEFAULT_ACCENT,
            "logo_url": None,
            "site_name": self.default_site_name,
            "badge_text": self.default_badge,
        }

    def get_target_guilds(self):
        guilds = []
        seen = set()
        for raw in (
            os.getenv("MODMAIL_GUILD_ID"),
            os.getenv("GUILD_ID"),
            str(getattr(self.bot, "guild_id", "") or ""),
        ):
            if raw and raw.strip().isdigit():
                gid = int(raw.strip())
                if gid not in seen:
                    seen.add(gid)
                    g = self.bot.get_guild(gid)
                    if g:
                        guilds.append(g)
        return guilds

    def format_role_name(self, role_id: int) -> str:
        rid = int(role_id)
        for guild in self.get_target_guilds():
            role = guild.get_role(rid)
            if role:
                return f"@{role.name}"
        return f"Role ({rid})"

    def format_user_name(self, user_id: int) -> str:
        uid = int(user_id)
        for guild in self.get_target_guilds():
            member = guild.get_member(uid)
            if member:
                return f"@{member.display_name}"
        user = self.bot.get_user(uid)
        if user:
            return f"@{user.display_name}"
        return f"User ({uid})"

    def format_category_name(self, cat_key: str | None) -> str | None:
        if not cat_key:
            return None
        raw = str(cat_key).strip()
        if not raw:
            return None
        if raw.isdigit():
            cid = int(raw)
            for guild in self.get_target_guilds():
                ch = guild.get_channel(cid)
                if ch and getattr(ch, "name", None):
                    return str(ch.name)
        return raw

    def get_session_user(self, request):
        token = request.cookies.get("lv_session")
        if not token:
            return None
        return self.sessions.get(token)

    def extract_category_key(self, log_doc):
        for key in ("category_id", "category", "channel_category_id"):
            val = log_doc.get(key)
            if isinstance(val, dict):
                val = val.get("id") or val.get("_id") or val.get("name")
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

    def classify_message(self, m: dict, recipient_id: str | None) -> tuple[bool, bool, str, str]:
        author_obj = m.get("author") or {}
        author_id_raw = m.get("author_id") or author_obj.get("id") or author_obj.get("_id")
        author_id = str(author_id_raw).strip() if author_id_raw is not None else ""
        author_name = str(
            author_obj.get("name")
            or author_obj.get("username")
            or m.get("author_name")
            or "Unknown"
        ).strip()

        msg_type = str(m.get("type") or "").lower()
        is_internal = bool(m.get("internal") or msg_type in {"internal", "system", "note"})
        is_opener = bool(recipient_id and author_id and author_id == recipient_id)
        explicit_user_msg = msg_type in {"user", "user_message", "dm", "incoming", "ticket_user"}
        explicit_staff_msg = msg_type in {"thread_message", "staff", "reply", "outgoing"} or bool(
            author_obj.get("mod") or author_obj.get("staff")
        )

        is_staff = bool(
            not is_internal
            and not is_opener
            and not explicit_user_msg
            and explicit_staff_msg
        )
        return is_internal, is_staff, author_id, author_name

    async def get_member_roles(self, discord_user_id: int) -> set[int]:
        guilds = self.get_target_guilds()
        if not guilds:
            return set()
        guild = guilds[0]
        member = guild.get_member(discord_user_id)
        if not member:
            try:
                member = await guild.fetch_member(discord_user_id)
            except Exception:
                return set()
        return {r.id for r in member.roles}

    async def can_view_log(self, discord_user_id: int, log_doc: dict) -> bool:
        cfg = await self.get_config()
        member_roles = await self.get_member_roles(discord_user_id)

        exec_roles = {int(r) for r in cfg.get("exec_roles", [])}
        if member_roles & exec_roles:
            return True

        cat_key = self.extract_category_key(log_doc)
        locks = cfg.get("category_locks", {})

        if cat_key and cat_key in locks:
            rule = locks[cat_key]
            locked_users = {int(u) for u in rule.get("users", [])}
            locked_roles = {int(r) for r in rule.get("roles", [])}
            return (discord_user_id in locked_users) or bool(member_roles & locked_roles)

        allowed_users = {int(u) for u in cfg.get("allowed_users", [])}
        allowed_roles = {int(r) for r in cfg.get("allowed_roles", [])}
        return (discord_user_id in allowed_users) or bool(member_roles & allowed_roles)

    async def render_page(
        self, title: str, body_html: str, user: dict | None = None, status: int = 200
    ) -> web.Response:
        cfg = await self.get_config()
        accent = normalize_hex_color(str(cfg.get("accent_color") or DEFAULT_ACCENT)) or DEFAULT_ACCENT
        accent_hover = darken_hex(accent)
        accent_soft = hex_to_rgba(accent, 0.14)

        site_name = (
            str(cfg.get("site_name") or self.default_site_name).strip() or self.default_site_name
        )
        badge_text = (
            str(cfg.get("badge_text") or self.default_badge).strip()[:8] or self.default_badge
        )

        logo_url = str(cfg.get("logo_url") or "").strip()
        if logo_url.startswith(("https://", "http://")):
            brand_icon = f'<img class="brand-logo" src="{html.escape(logo_url)}" alt="Logo">'
        else:
            brand_icon = f'<span class="brand-badge">{html.escape(badge_text)}</span>'

        theme_override = (
            f":root {{ --accent: {accent}; --accent-hover: {accent_hover}; --accent-soft: {accent_soft}; }}"
        )

        esc_title = html.escape(title)
        esc_site = html.escape(site_name)
        if user:
            username = html.escape(user.get("global_name") or user.get("username") or "Staff")
            nav_right = (
                f'<div class="user-pill"><span class="dot"></span>'
                f'<a class="user-link" href="/profile">{username}</a>'
                f'<a class="ghost-btn" href="/logout">Logout</a></div>'
            )
        else:
            nav_right = '<a class="btn btn-sm" href="/login">Login with Discord</a>'

        parts = [
            "<!DOCTYPE html>",
            '<html lang="en"><head><meta charset="utf-8">',
            '<meta name="viewport" content="width=device-width, initial-scale=1">',
            f"<title>{esc_title} — {esc_site}</title>",
            f"<style>{BASE_CSS}\n{theme_override}</style></head><body>",
            '<header class="topbar"><div class="topbar-inner">',
            f'<a class="brand" href="/">{brand_icon}<span>{esc_site}</span></a>',
            nav_right,
            '</div></header><main class="container"><div class="card">',
            body_html,
            f"</div></main><script>{PAGE_SCRIPT}</script></body></html>",
        ]
        return web.Response(text="".join(parts), content_type="text/html", status=status)

    async def handle_index(self, request):
        user = self.get_session_user(request)
        if not user:
            cfg = await self.get_config()
            site_name = html.escape(
                str(cfg.get("site_name") or self.default_site_name).strip()
                or self.default_site_name
            )
            body = (
                '<div class="hero">'
                f'<div class="cat-tag" style="display:inline-block;margin-bottom:12px;">{site_name}</div>'
                "<h1>Modmail Ticket Logs</h1>"
                "<p>Sign in with your Discord account to browse ticket transcripts and view logs for categories you have access to.</p>"
                '<a class="btn" href="/login">Login with Discord</a>'
                "</div>"
            )
            return await self.render_page("Login", body, user=None)

        uid = int(user["id"])
        cursor = self.logs_coll.find().sort("_id", -1).limit(50)
        items = []
        staff_msg_total = 0
        internal_msg_total = 0

        async for log_doc in cursor:
            if await self.can_view_log(uid, log_doc):
                lid = str(log_doc.get("_id"))
                title = self.extract_log_title(log_doc)
                cat_key = self.extract_category_key(log_doc)
                cat_name = self.format_category_name(cat_key)
                tag_html = f'<span class="cat-tag">{html.escape(cat_name)}</span>' if cat_name else ""
                search_text = f"{lid} {title} {cat_name or ''} {cat_key or ''}"

                recipient_id = extract_recipient_id(log_doc)
                for m in log_doc.get("messages", []):
                    is_int, is_stf, _, _ = self.classify_message(m, recipient_id)
                    if is_int:
                        internal_msg_total += 1
                    elif is_stf:
                        staff_msg_total += 1

                items.append(
                    f'<a class="log-item" href="/logs/{html.escape(lid)}" data-search="{html.escape(search_text)}">'
                    f'<div><div class="log-title">{html.escape(title)}</div>'
                    f'<div class="log-meta">ID: {html.escape(lid)}</div></div>'
                    f"{tag_html}</a>"
                )

        stats_html = (
            '<div class="stats-grid">'
            f'<div class="stat-box"><div class="stat-label">Accessible Logs</div><div class="stat-value">{len(items)}</div></div>'
            f'<div class="stat-box"><div class="stat-label">Staff Replies</div><div class="stat-value">{staff_msg_total}</div></div>'
            f'<div class="stat-box"><div class="stat-label">Internal Notes</div><div class="stat-value">{internal_msg_total}</div></div>'
            "</div>"
        )

        list_html = (
            '<div class="log-list">' + "".join(items) + "</div>"
            if items
            else '<p class="empty">No accessible logs found for your account.</p>'
        )
        body = (
            '<div class="toolbar"><h2>Recent Accessible Logs</h2>'
            '<input id="logSearch" class="search-input" type="search" placeholder="Search log ID, title, or category...">'
            "</div>" + stats_html + list_html
        )
        return await self.render_page("Logs", body, user=user)

    async def handle_profile(self, request):
        user = self.get_session_user(request)
        if not user:
            resp = web.HTTPFound("/login")
            resp.set_cookie("lv_next", request.path_qs, httponly=True, samesite="Lax", max_age=300)
            raise resp

        uid = int(user["id"])
        uid_str = str(uid)
        display_name = html.escape(user.get("global_name") or user.get("username") or "Staff")
        handle_names = {
            str(n).strip().lower()
            for n in (user.get("username"), user.get("global_name"))
            if n and str(n).strip()
        }

        cfg = await self.get_config()
        member_roles = await self.get_member_roles(uid)
        exec_roles = {int(r) for r in cfg.get("exec_roles", [])}
        if member_roles & exec_roles:
            access_badge = "Executive Access"
        elif cfg.get("category_locks"):
            access_badge = "Category / Role Scoped"
        else:
            access_badge = "Staff Access"

        tickets_responded = 0
        staff_replies = 0
        internal_notes = 0

        cursor = self.logs_coll.find().sort("_id", -1).limit(250)
        async for log_doc in cursor:
            recipient_id = extract_recipient_id(log_doc)
            user_participated = False
            for m in log_doc.get("messages", []):
                is_int, is_stf, author_id, author_name = self.classify_message(m, recipient_id)
                matches_user = (author_id == uid_str) or (
                    not author_id and author_name.lower() in handle_names
                )
                if matches_user and (is_stf or is_int):
                    user_participated = True
                    if is_int:
                        internal_notes += 1
                    else:
                        staff_replies += 1
            if user_participated:
                tickets_responded += 1

        body = (
            '<a class="back-link" href="/">← Back to logs</a>'
            '<div class="profile-header">'
            f'<div><h2 class="profile-name">{display_name}</h2>'
            '<div class="log-meta">Modmail Staff Profile</div></div>'
            f'<span class="cat-tag">{html.escape(access_badge)}</span>'
            "</div>"
            '<div class="stats-grid">'
            f'<div class="stat-box"><div class="stat-label">Tickets Responded</div><div class="stat-value">{tickets_responded}</div></div>'
            f'<div class="stat-box"><div class="stat-label">Staff Replies</div><div class="stat-value">{staff_replies}</div></div>'
            f'<div class="stat-box"><div class="stat-label">Internal Notes</div><div class="stat-value">{internal_notes}</div></div>'
            "</div>"
            '<p class="log-meta">Activity stats are calculated from recent stored ticket transcripts in MongoDB.</p>'
        )
        return await self.render_page("Profile", body, user=user)

    async def handle_login(self, request):
        next_path = self._safe_next_path(
            request.query.get("next") or request.cookies.get("lv_next")
        )
        state_token = secrets.token_urlsafe(16)
        self.oauth_states[state_token] = next_path

        redirect_uri = f"{self.base_url}/callback"
        params = urlencode(
            {
                "client_id": self.client_id,
                "response_type": "code",
                "scope": "identify",
                "redirect_uri": redirect_uri,
                "state": state_token,
            }
        )
        raise web.HTTPFound(f"https://discord.com/oauth2/authorize?{params}")

    async def handle_logout(self, request):
        token = request.cookies.get("lv_session")
        if token:
            self.sessions.pop(token, None)
        response = web.HTTPFound("/")
        response.del_cookie("lv_session")
        response.del_cookie("lv_next")
        raise response

    async def handle_callback(self, request):
        code = request.query.get("code")
        if not code:
            return await self.render_page(
                "Error",
                "<h2>Missing OAuth Code</h2><p>No authorization code was returned by Discord.</p>",
                status=400,
            )

        state_token = request.query.get("state") or ""
        next_path = self._safe_next_path(
            self.oauth_states.pop(state_token, None) or request.cookies.get("lv_next")
        )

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
                return await self.render_page(
                    "Error",
                    "<h2>OAuth Token Exchange Failed</h2><p>Check OAUTH2_CLIENT_ID, OAUTH2_CLIENT_SECRET, and your redirect URL.</p>",
                    status=400,
                )
            token_data = await resp.json()

        headers = {"Authorization": f"Bearer {token_data['access_token']}"}
        async with self.http_session.get("https://discord.com/api/users/@me", headers=headers) as resp:
            if resp.status != 200:
                return await self.render_page(
                    "Error",
                    "<h2>Discord User Fetch Failed</h2><p>Unable to load your Discord profile.</p>",
                    status=400,
                )
            user_data = await resp.json()

        session_token = secrets.token_urlsafe(24)
        self.sessions[session_token] = user_data
        response = web.HTTPFound(next_path)
        response.set_cookie("lv_session", session_token, httponly=True, samesite="Lax")
        response.del_cookie("lv_next")
        raise response

    async def handle_view_log(self, request):
        user = self.get_session_user(request)
        if not user:
            resp = web.HTTPFound("/login")
            resp.set_cookie("lv_next", request.path_qs, httponly=True, samesite="Lax", max_age=300)
            raise resp

        log_id = request.match_info["log_id"]
        log_doc = await self.logs_coll.find_one({"_id": log_id})
        if not log_doc:
            not_found_html = (
                "<h2>Log Not Found</h2>"
                f"<p>No ticket log matched ID <code>{html.escape(log_id)}</code>.</p>"
                '<a class="btn btn-sm" href="/">Back to Logs</a>'
            )
            return await self.render_page("Not Found", not_found_html, user=user, status=404)

        if not await self.can_view_log(int(user["id"]), log_doc):
            denied_html = (
                "<h2>Access Denied</h2>"
                "<p>You do not have permission to view ticket logs in this category.</p>"
                '<a class="btn btn-sm" href="/">Back to Logs</a>'
            )
            return await self.render_page("Access Denied", denied_html, user=user, status=403)

        title = self.extract_log_title(log_doc)
        cat_name = self.format_category_name(self.extract_category_key(log_doc))
        tag_html = f'<span class="cat-tag">{html.escape(cat_name)}</span>' if cat_name else ""
        recipient_id = extract_recipient_id(log_doc)
        messages = log_doc.get("messages", [])
        msg_cards = []
        internal_count = 0

        for m in messages:
            is_internal, is_staff, _, author_raw = self.classify_message(m, recipient_id)
            author = html.escape(author_raw)
            if is_internal:
                internal_count += 1

            short_ts = format_short_timestamp(m.get("timestamp"))
            timestamp = html.escape(short_ts)
            content = html.escape(str(m.get("content") or ""))

            attachments = m.get("attachments") or []
            att_html = ""
            if attachments:
                links = []
                for att in attachments:
                    url = att.get("url") if isinstance(att, dict) else str(att)
                    if url:
                        safe_url = html.escape(url)
                        links.append(
                            f'<div><a href="{safe_url}" target="_blank" rel="noopener">Attachment: {safe_url}</a></div>'
                        )
                att_html = "".join(links)

            if is_internal:
                role_badge = '<span class="internal-badge">Internal</span>'
                extra_cls = " internal"
            elif is_staff:
                role_badge = '<span class="staff-badge">Staff</span>'
                extra_cls = " staff"
            else:
                role_badge = ""
                extra_cls = ""

            time_span = f'<span class="msg-time">{timestamp}</span>' if timestamp else ""

            msg_cards.append(
                f'<div class="msg-box{extra_cls}">'
                f'<div class="msg-head"><span class="msg-author">{author}</span>{role_badge}{time_span}</div>'
                f'<div class="msg-body">{content}</div>'
                f"{att_html}</div>"
            )

        toggle_bar = (
            '<div class="transcript-bar">'
            f'<span class="log-meta">{len(msg_cards)} total message(s) • {internal_count} internal</span>'
            '<label class="toggle-label">'
            '<input id="toggleInternal" type="checkbox" checked>'
            "<span>Show internal messages</span>"
            "</label>"
            "</div>"
        )

        body = (
            '<a class="back-link" href="/">← Back to logs</a>'
            '<div class="toolbar">'
            f'<div><h2>{html.escape(title)}</h2><div class="log-meta">Log ID: {html.escape(log_id)}</div></div>'
            f"{tag_html}"
            "</div>"
            + toggle_bar
            + (
                '<div class="msg-list">' + "".join(msg_cards) + "</div>"
                if msg_cards
                else '<p class="empty">No messages recorded in this log.</p>'
            )
        )
        return await self.render_page(title, body, user=user)

    @commands.group(name="loglock", invoke_without_command=True)
    @commands.is_owner()
    async def loglock(self, ctx):
        """Manage viewer access, category locks, and theme settings."""
        await ctx.send(
            "Subcommands: `status`, `allowuser`, `allowrole`, `lockrole`, `lockuser`, `unlock`, "
            "`setname`, `resetname`, `setbadge`, `resetbadge`, `setlogo`, `resetlogo`, `setcolor`, `resetcolor`"
        )

    @loglock.command(name="status", aliases=["list"])
    @commands.is_owner()
    async def status(self, ctx):
        """Show active permissions, category locks, and theme settings."""
        cfg = await self.get_config()
        users = cfg.get("allowed_users", [])
        roles = cfg.get("allowed_roles", [])
        exec_roles = cfg.get("exec_roles", [])
        locks = cfg.get("category_locks", {})
        color = cfg.get("accent_color") or DEFAULT_ACCENT
        logo = cfg.get("logo_url") or "Default badge"
        site_name = cfg.get("site_name") or self.default_site_name
        badge_text = cfg.get("badge_text") or self.default_badge

        users_str = ", ".join(self.format_user_name(u) for u in users) if users else "*None*"
        roles_str = ", ".join(self.format_role_name(r) for r in roles) if roles else "*None*"

        if locks:
            lock_lines = []
            for cat_key, rule in locks.items():
                cat_label = self.format_category_name(cat_key) or cat_key
                r_list = (
                    ", ".join(self.format_role_name(r) for r in rule.get("roles", []))
                    or "*None*"
                )
                u_list = (
                    ", ".join(self.format_user_name(u) for u in rule.get("users", []))
                    or "*None*"
                )
                lock_lines.append(
                    f"• **{cat_label}** (`{cat_key}`) is locked to {r_list} or {u_list}"
                )
            locks_block = "\n".join(lock_lines)
        else:
            locks_block = "*None*"

        exec_line = (
            f"**Manual Exec Roles:** {', '.join(self.format_role_name(r) for r in exec_roles)}\n"
            if exec_roles
            else ""
        )

        msg = (
            "**Logviewer Access & Restrictions**\n"
            f"{exec_line}"
            f"**General Allowed Roles:** {roles_str}\n"
            f"**General Allowed Users:** {users_str}\n"
            f"**Site Name:** `{site_name}` | **Badge:** `{badge_text}`\n"
            f"**Accent Color:** `{color}` | **Logo:** `{logo}`\n\n"
            f"**Category Locks:**\n{locks_block}"
        )
        await ctx.send(msg)

    @loglock.command(name="allowuser")
    @commands.is_owner()
    async def allowuser(self, ctx, user_id: int):
        await self.config_coll.update_one(
            {"_id": "settings"},
            {"$addToSet": {"allowed_users": user_id}},
            upsert=True,
        )
        await ctx.send(f"Added {self.format_user_name(user_id)} to general viewer access.")

    @loglock.command(name="allowrole")
    @commands.is_owner()
    async def allowrole(self, ctx, role_id: int):
        await self.config_coll.update_one(
            {"_id": "settings"},
            {"$addToSet": {"allowed_roles": role_id}},
            upsert=True,
        )
        await ctx.send(f"Added {self.format_role_name(role_id)} to general viewer access.")

    @loglock.command(name="lockrole")
    @commands.is_owner()
    async def lockrole(self, ctx, category_key: str, role_id: int):
        await self.config_coll.update_one(
            {"_id": "settings"},
            {"$addToSet": {f"category_locks.{category_key}.roles": role_id}},
            upsert=True,
        )
        cat_label = self.format_category_name(category_key) or category_key
        await ctx.send(
            f"Locked **{cat_label}** (`{category_key}`) to include {self.format_role_name(role_id)}."
        )

    @loglock.command(name="lockuser")
    @commands.is_owner()
    async def lockuser(self, ctx, category_key: str, user_id: int):
        await self.config_coll.update_one(
            {"_id": "settings"},
            {"$addToSet": {f"category_locks.{category_key}.users": user_id}},
            upsert=True,
        )
        cat_label = self.format_category_name(category_key) or category_key
        await ctx.send(
            f"Locked **{cat_label}** (`{category_key}`) to include {self.format_user_name(user_id)}."
        )

    @loglock.command(name="unlock")
    @commands.is_owner()
    async def unlock(self, ctx, category_key: str):
        await self.config_coll.update_one(
            {"_id": "settings"},
            {"$unset": {f"category_locks.{category_key}": ""}},
        )
        await ctx.send(f"Removed category lock for `{category_key}`.")

    @loglock.command(name="setname")
    @commands.is_owner()
    async def setname(self, ctx, *, site_name: str):
        clean_name = site_name.strip()[:60]
        if not clean_name:
            await ctx.send("Please provide a non-empty site name.")
            return
        await self.config_coll.update_one(
            {"_id": "settings"},
            {"$set": {"site_name": clean_name}},
            upsert=True,
        )
        await ctx.send(f"Updated portal name to `{clean_name}`.")

    @loglock.command(name="resetname")
    @commands.is_owner()
    async def resetname(self, ctx):
        await self.config_coll.update_one(
            {"_id": "settings"},
            {"$unset": {"site_name": ""}},
        )
        await ctx.send(f"Reset portal name back to `{self.default_site_name}`.")

    @loglock.command(name="setbadge")
    @commands.is_owner()
    async def setbadge(self, ctx, badge: str):
        clean_badge = badge.strip()[:8]
        if not clean_badge:
            await ctx.send("Please provide a short badge label (up to 8 characters).")
            return
        await self.config_coll.update_one(
            {"_id": "settings"},
            {"$set": {"badge_text": clean_badge}},
            upsert=True,
        )
        await ctx.send(f"Updated badge text to `{clean_badge}`.")

    @loglock.command(name="resetbadge")
    @commands.is_owner()
    async def resetbadge(self, ctx):
        await self.config_coll.update_one(
            {"_id": "settings"},
            {"$unset": {"badge_text": ""}},
        )
        await ctx.send(f"Reset badge text back to `{self.default_badge}`.")

    @loglock.command(name="setlogo")
    @commands.is_owner()
    async def setlogo(self, ctx, url: str):
        clean_url = url.strip().strip("<>")
        if not clean_url.startswith(("https://", "http://")):
            await ctx.send("Please provide a valid `http://` or `https://` image URL.")
            return
        await self.config_coll.update_one(
            {"_id": "settings"},
            {"$set": {"logo_url": clean_url}},
            upsert=True,
        )
        await ctx.send(f"Updated header logo URL to `{clean_url}`.")

    @loglock.command(name="resetlogo")
    @commands.is_owner()
    async def resetlogo(self, ctx):
        await self.config_coll.update_one(
            {"_id": "settings"},
            {"$unset": {"logo_url": ""}},
        )
        await ctx.send("Reset header logo back to the default badge.")

    @loglock.command(name="setcolor")
    @commands.is_owner()
    async def setcolor(self, ctx, hex_color: str):
        normalized = normalize_hex_color(hex_color)
        if not normalized:
            await ctx.send("Please provide a valid hex color like `#FB5204` or `#00A8FF`.")
            return
        await self.config_coll.update_one(
            {"_id": "settings"},
            {"$set": {"accent_color": normalized}},
            upsert=True,
        )
        await ctx.send(f"Updated accent color to `{normalized}`.")

    @loglock.command(name="resetcolor")
    @commands.is_owner()
    async def resetcolor(self, ctx):
        await self.config_coll.update_one(
            {"_id": "settings"},
            {"$set": {"accent_color": DEFAULT_ACCENT}},
            upsert=True,
        )
        await ctx.send(f"Reset accent color to default `{DEFAULT_ACCENT}`.")


async def setup(bot):
    await bot.add_cog(CustomLogviewer(bot))
