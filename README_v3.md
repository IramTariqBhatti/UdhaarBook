# 📒 UdhaarBook — Bol kar khata likhein

Voice-first udhaar (credit) ledger for small shopkeepers. Speak in Urdu or Roman Urdu,
e.g. *"Ali ko 500 ka saman diya, 200 aaye"*, and the AI turns it into a ledger entry,
keeps running balances, answers questions about the khata and writes WhatsApp reminders.

**Category:** FinTech / Business Automation · financial inclusion for micro-SMEs

## Features
- 🎙️ Record or upload a voice note (WhatsApp .ogg/.opus works) → Gemini transcribes + extracts entries
- ⌨️ Typed Roman Urdu / Urdu / English input, several customers in one sentence
- ✏️ Review & edit the extracted entry before saving
- 📊 Dashboard: total pending, top 3 debtors chart, per-customer balances
- 💬 Ask the ledger: "Ali ka kitna baqaya hai?", "Sab se zyada udhaar kis ka hai?"
- 📩 Polite WhatsApp reminders (AI-written or template) with an "Open in WhatsApp" button
- ⬇️ CSV export, delete entries, one-click demo data
- 🛟 Offline mode: works without an API key for typed Roman Urdu (rule-based parser)
- 🔁 Retries with backoff on free-tier rate limits

## Setup (about 5 minutes)
1. Python 3.10+
2. `pip install -r requirements.txt`
3. Get a free Gemini API key: https://aistudio.google.com/apikey (Google account, no card)
4. Set the key (or paste it in the app's sidebar):
   - Windows: `set GEMINI_API_KEY=your_key`
   - Mac/Linux: `export GEMINI_API_KEY=your_key`
5. `streamlit run udhaarbook_app_v3.py`

Default model: **Gemini 3.8 Flash** (`gemini-3.8-flash`, newest stable Flash). If it fails (retired, or no free quota),
the app automatically tries `gemini-flash-latest`, `gemini-3.6-flash`, then `gemini-3.5-flash-lite`. You can also pick a model or type a custom ID in the sidebar, or set `GEMINI_MODEL`.

Data is stored locally in `udhaarbook.db` (SQLite).

## Demo script (2 minutes)
1. Sidebar → **Load demo data**. Show the dashboard.
2. Record live: *"Zara ko 900 ka chawal diya, 100 aaye"* → **Voice samjho** → **Save**. Metrics update.
3. Record: *"Ali ne teen sau wapas kiye"* (number in words) → saved as a payment.
4. **Khata se poochein** → "Sab se zyada udhaar kis ka hai?"
5. **Reminders** → Generate → Open in WhatsApp.

Tip: keep a recorded backup video in case the venue Wi-Fi fails. Offline mode still runs typed entries.

## Tech
Streamlit · Google Gemini (free tier, audio + text) · SQLite · pandas

## Deploy free on Streamlit Community Cloud
1. Create a public GitHub repo and upload: `udhaarbook_app_v3.py`, `requirements.txt`, `.gitignore`
   (`requirements.txt` must keep exactly this name).
2. Go to https://share.streamlit.io, sign in with GitHub, click **Create app**.
3. Pick the repo, branch `main`, main file `udhaarbook_app_v3.py`.
4. **Advanced settings → Secrets**, paste:
   `GEMINI_API_KEY = "your_key_here"`
5. **Deploy**. You get a link like `https://udhaarbook.streamlit.app`.

Notes: never commit your key to GitHub. The SQLite file on the cloud is shared by every
visitor and resets when the app restarts, which is fine for a demo but not for real shops.
