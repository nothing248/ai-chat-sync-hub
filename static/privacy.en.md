The core design of **Multi-Platform Sync Hub** is: **local-first deployment, bring-your-own cookies, and all data stays entirely on your machine**. There is no cloud hosting, no telemetry, no usage analytics, and no credential collection.

## 1. Data Storage Locations & Permissions

- **Cookie files**: Stored locally at `data/cookies/<account>.json` with directory permission `700` and file permission `600`. API responses, logs, and the UI **never echo** any cookie values.
- **Conversation content**: All synced chats are saved as Markdown files under your local storage root (default `data/exports/`), with metadata indexed in local SQLite at `data/dashboard.db`.
- **Local admin password**: Hashed with random-salt `scrypt`. Session tokens are stored only as SHA-256 hashes and sent via `HttpOnly` + `SameSite=Lax` cookies. Unauthenticated API calls return `401`.
- **Telegram credentials (optional)**: Stored locally in `~/.config/notify/` (permission `600`). The UI only displays a masked token.

## 2. Network Connections & Boundaries

- **No third-party uploads / no telemetry**: No analytics scripts, external CDN dependencies, tracking beacons, or developer callbacks.
- **Outbound requests only occur when explicitly triggered**:
  1. Target platform endpoints (Gemini / Google AI Mode / ChatGPT / Claude Web), accessed directly from your machine when you check cookies or run a sync.
  2. `https://api.telegram.org`, triggered only when you configure and enable Telegram notifications.
- **Loopback binding by default**: Both host and Docker Compose default to `127.0.0.1:8787`. LAN or intranet access requires explicitly setting `GSD_HOST` / `GSD_BIND_ADDR` rather than exposing the service publicly.

## 3. How to Delete or Back Up All Data

- Deleting an account in **Accounts** removes its local cookie file and conversation records.
- In **Storage & Backup**, you can export all Markdown files as a ZIP archive or create a full backup package.
- To uninstall and wipe all data completely, delete the local `data/` directory (and optionally `~/.config/notify/`).

> Security notice: Never commit `data/`, `cookies*.json`, or `~/.config/notify/` to Git repositories or share them with others.
