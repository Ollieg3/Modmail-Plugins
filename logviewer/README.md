# 🔐 Custom Logviewer & Category Access Control

A self-hosted Modmail logviewer plugin with Discord OAuth2 login, per-category role/user access locks, internal note filtering, staff profile stats, and live theme customization.

---

```text
?plugins add Ollieg3/Modmail-Plugins/logviewer
```

---

## Features
* **Discord OAuth2 Authentication:** Staff sign in with Discord and whitelist users/roles to see transcripts.
* **Category Locks:** Restrict individual ticket categories to specific roles or users (e.g., per-department access) while keeping unlocked categories open to your general allowlist.
* **Transcript Controls & Internal Notes:** Separately labels internal channel notes from staff replies and includes a toggle to show or hide internal messages.
* **Home Dashboard & Staff Profile:** Displays accessible log counts, staff reply stats, internal note counts, and personal response counter.
* **Live Branding Customization:** Change the portal name, header badge, logo icon, and accent color directly from Discord commands without restarting the bot.

---

## Commands

* **`?loglock`** — Show available `loglock` subcommands.
* **`?loglock status`** — View current allowed roles/users, category locks, portal name, badge, accent color, and logo settings.
* **`?loglock allowuser <USER_ID>`** — Grant a user access to unlocked logs.
* **`?loglock allowrole <ROLE_ID>`** — Grant a role access to unlocked logs.
* **`?loglock lockrole <CATEGORY_KEY> <ROLE_ID>`** — Lock a category so only permitted roles/users can view its logs.
* **`?loglock lockuser <CATEGORY_KEY> <USER_ID>`** — Lock a category to include a specific user.
* **`?loglock unlock <CATEGORY_KEY>`** — Remove the lock from a category.
* **`?loglock setname <PORTAL_NAME>`** — Set a custom portal title (`?loglock resetname` to revert).
* **`?loglock setbadge <BADGE_TEXT>`** — Set a custom header badge label (`?loglock resetbadge` to revert).
* **`?loglock setlogo <IMAGE_URL>`** — Set a custom header icon/logo URL (`?loglock resetlogo` to revert).
* **`?loglock setcolor <#HEX>`** — Set a custom accent hex color (`?loglock resetcolor` to revert).

---

## Required Environment Variables

```env
OAUTH2_CLIENT_ID=your_discord_application_client_id
OAUTH2_CLIENT_SECRET=your_discord_application_client_secret
LOG_URL=[https://your-logviewer-domain.com](https://your-logviewer-domain.com)
MODMAIL_GUILD_ID=your_staff_or_modmail_server_id
GUILD_ID=your_main_server_id
```

---

<sub>AI-assisted development • Original Modmail & logviewer credits to Jerrie Aries & the Modmail team.</sub>
