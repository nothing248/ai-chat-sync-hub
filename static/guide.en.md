This dashboard is **local-first with bring-your-own cookies**. All cookie files stay on your machine under `data/cookies/` (permission `600`) and are never uploaded to third-party servers. Follow the four guides below to export cookies or official conversation archives.

## 1. Exporting Web Cookies (Gemini / AI Mode / ChatGPT) {#guide-cookie}

### Quick Steps

1. **Sign in**: Open `https://gemini.google.com/app` for Gemini / AI Mode, or `https://chatgpt.com` for ChatGPT, and confirm your chat history loads.
2. **Choose export method**: Use the **Cookie-Editor** browser extension to export JSON, or download the local Python script above (supports `--platform gemini/chatgpt`).
3. **Verify domains**: Gemini / AI Mode requires `.google.com` cookies; ChatGPT requires `.chatgpt.com` cookies (including `__Secure-next-auth.session-token`).
4. **Upload & check**: Open the platform's **Accounts** tab, click **Upload Cookie**, then click **Check**. Once the badge turns green (**Valid**), you can sync.

> **Gemini / AI Mode export checklist (read before uploading)**:
> - **Choose a browser by the "no PSIDRTS" criterion**: Use a browser session whose exported cookies do **not** contain `__Secure-1PSIDRTS` or `__Secure-3PSIDRTS` (for example **Safari** or **Firefox** without DBSC). If Chrome exports include `*PSIDRTS`, the session is bound via **DBSC (Device Bound Session Credentials)** and requires device-key signing (`RotateBoundCookies`), which **server-side scripts cannot perform — sessions typically expire in ~1-2 hours**.
> - **Keep only the target Google account signed in**: Switching accounts inside Google's UI does not swap the core session cookies; server-side sync defaults to the **first signed-in account**.
> - **Do not use Private / Incognito windows**: Private-window cookies are not persisted to disk, so local export scripts cannot read them.
> - **Upload once per Google account**: Gemini and AI Mode share the same Google session cookie file (if you upload the same session twice, the dashboard automatically detects its SHA-256 fingerprint and reuses a single cookie file so rotation cannot invalidate one copy).
> - **Verify account by synced count**: After the first sync, check the synced conversation count/titles to confirm you exported the intended Google account.
> - **How DBSC detection works**: On upload and keepalive, this dashboard checks **cookie names only** (never reading or logging cookie values) and warns explicitly if `*PSIDRTS` is present.
> - **Security note**: Disabling browser security features is **not recommended** as a default workaround. Manually disabling DBSC in Chrome weakens protection against session hijacking and carries security trade-offs.

### Method A: Browser Extension (Recommended)

1. For Gemini / AI Mode, use a **browser session without `PSIDRTS`** (e.g., **Safari** or **Firefox**) and install the open-source **Cookie-Editor** extension (Safari / Chrome / Edge / Firefox work for ChatGPT / Claude Web).
2. Open the signed-in tab for your target platform:
   - Gemini / AI Mode: `https://gemini.google.com/app` (AI Mode can reuse Gemini cookies)
   - ChatGPT: `https://chatgpt.com`
3. Click the Cookie-Editor icon → **Export** → choose **JSON**, and save as `cookies.json`.
4. Go to the platform's **Accounts** tab, upload the file, and click **Check**.

> ChatGPT tip: If server-side sync hits Cloudflare verification (HTTP 403), re-export cookies that include `cf_clearance`, or use the official **ChatGPT Data Export** offline import below.

### Method B: Local Python Script

Runs entirely on your machine and automatically sets file permissions to `600`:

```bash
# Export Gemini / AI Mode cookies (.google.com)
uv run --with browser-cookie3 python export_gemini_cookies.py --platform gemini --browser chrome --output gemini-cookies.json

# Export ChatGPT cookies (.chatgpt.com / .openai.com)
uv run --with browser-cookie3 python export_gemini_cookies.py --platform chatgpt --browser chrome --output chatgpt-cookies.json
```

> Security reminder: Cookies act as full login credentials. Never share them, post screenshots containing them, or commit them to Git.

### JSON Format Example (Redacted Placeholders)

```json
[
  {
    "name": "__Secure-1PSID",
    "value": "<your Google cookie value>",
    "domain": ".google.com",
    "path": "/",
    "secure": true
  },
  {
    "name": "__Secure-next-auth.session-token",
    "value": "<your ChatGPT cookie value>",
    "domain": ".chatgpt.com",
    "path": "/",
    "secure": true
  }
]
```

## 2. Google Takeout Export (Gemini / AI Mode) {#guide-takeout}

Ideal for backfilling older history not returned by web endpoints, or restoring missing full model replies in Google AI Mode. Imports automatically deduplicate without overwriting complete conversations.

1. Open [https://takeout.google.com](https://takeout.google.com) and sign in to your Google account.
2. Under **Select data to include**, click **Deselect all** (to avoid exporting tens of gigabytes of unrelated data).
3. Scroll down and check **My Activity**.
4. Click **All activity data included**, click **Deselect all** in the modal, and select:
   - For Gemini chats: **Gemini Apps**
   - For AI Mode chats: **AI Mode** (may appear under Search / AI Mode on some accounts)
5. Click **Multiple formats**, change the activity format from HTML to **JSON** (required for parsing), and confirm.
6. Scroll down, click **Next step** → choose **Send download link via email** → file type **.zip** → **Create export**.
7. Download `takeout-*.zip` from the email, open the corresponding platform's **Sync** tab, select the target account in the Takeout import card, and upload `.zip`.

> Tip: The ZIP should contain `My Activity/Gemini Apps/MyActivity.json` or `My Activity/AI Mode/MyActivity.json`. Do not export as HTML.

## 3. ChatGPT Official Data Export (Settings → Data Controls) {#guide-chatgpt-export}

Zero anti-bot risk and 100% offline import of your entire ChatGPT history (including branch filtering, code blocks, and citation extraction). Recommended for initial full archives or whenever Cloudflare blocks live sync.

1. Open [https://chatgpt.com](https://chatgpt.com) and sign in.
2. Click your avatar in the bottom-left (or menu on mobile) → **Settings**.
3. Open **Data controls**.
4. Click **Export** next to **Export data** → **Confirm export**.
5. Open the download email from OpenAI (links typically expire after 24 hours) and download the `.zip` archive.
6. Go to **ChatGPT → Sync**, select your account in the **Import ChatGPT Official Data Export** card, and upload the `.zip` (or extracted `conversations.json`, including `conversations-000.json` shards).

> Tip: Re-importing automatically skips unchanged conversations using conversation ID and `update_time`, updates only modified threads, and respects the deletion blocklist.

## 4. Claude Web Official Data Export (Settings → Privacy) {#guide-claude-export}

Zero anti-bot risk and 100% offline import of all Claude web conversations (including text Artifacts). Recommended as the primary import method; optional live sync uses `claude.ai` cookies containing `sessionKey`.

1. Open [https://claude.ai](https://claude.ai) and sign in.
2. Click your avatar in the bottom-left → **Settings** → **Privacy**.
3. Click **Export Data**, download the `.zip` archive from Anthropic's email (contains `conversations.json`).
4. Go to **Claude Web → Sync** and upload the `.zip` or extracted `conversations.json` (deduplicates incrementally by `uuid` and `updated_at`).
