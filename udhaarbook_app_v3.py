"""
UdhaarBook v3 — voice-first Urdu / Roman Urdu khata (credit ledger) for small shopkeepers.

Run:
    pip install -r requirements.txt
    set GEMINI_API_KEY=your_key        (Windows)   |   export GEMINI_API_KEY=your_key   (Mac/Linux)
    streamlit run udhaarbook_app_v3.py

Without an API key the app still works in "offline mode" for typed Roman Urdu entries
(rule-based parser), ledger questions and reminders. Voice needs the Gemini key.
"""

import json
import os
import re
import sqlite3
import time
import urllib.parse
from datetime import datetime

import pandas as pd
import streamlit as st

DB_PATH = os.getenv("UDHAAR_DB", "udhaarbook.db")
# Newest first. If a model is retired or not on your free tier, the app falls back to the next one.
MODEL_CHAIN = ["gemini-3.8-flash", "gemini-flash-latest", "gemini-3.6-flash", "gemini-3.5-flash-lite"]
DEFAULT_MODEL = os.getenv("GEMINI_MODEL", MODEL_CHAIN[0])

# ============================================================================
# Database
# ============================================================================

def db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.execute(
        """CREATE TABLE IF NOT EXISTS entries (
               id INTEGER PRIMARY KEY AUTOINCREMENT,
               ts TEXT NOT NULL,
               customer TEXT NOT NULL,
               items TEXT,
               total_amount REAL NOT NULL DEFAULT 0,
               paid_amount REAL NOT NULL DEFAULT 0,
               raw_text TEXT
           )"""
    )
    return conn


def norm_name(name: str) -> str:
    name = re.sub(r"\s+", " ", str(name or "")).strip()
    # Title-case Roman names so "ali" and "Ali" land in the same account; leave Urdu script as is
    return name.title() if re.search(r"[A-Za-z]", name) else name


def add_entry(customer, items, total, paid, raw_text="", ts=None):
    with db() as conn:
        conn.execute(
            "INSERT INTO entries (ts, customer, items, total_amount, paid_amount, raw_text) VALUES (?,?,?,?,?,?)",
            (
                ts or datetime.now().strftime("%Y-%m-%d %H:%M"),
                norm_name(customer),
                (items or "").strip(),
                abs(float(total or 0)),
                abs(float(paid or 0)),
                raw_text,
            ),
        )


def load_entries() -> pd.DataFrame:
    with db() as conn:
        return pd.read_sql_query("SELECT * FROM entries ORDER BY id DESC", conn)


def delete_entry(entry_id: int):
    with db() as conn:
        conn.execute("DELETE FROM entries WHERE id = ?", (int(entry_id),))


def clear_all():
    with db() as conn:
        conn.execute("DELETE FROM entries")


def balances(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return pd.DataFrame(columns=["customer", "total_udhaar", "total_paid", "baqaya", "last_entry"])
    g = (
        df.groupby("customer")
        .agg(total_udhaar=("total_amount", "sum"), total_paid=("paid_amount", "sum"), last_entry=("ts", "max"))
        .reset_index()
    )
    g["baqaya"] = g["total_udhaar"] - g["total_paid"]
    return g.sort_values("baqaya", ascending=False)[["customer", "total_udhaar", "total_paid", "baqaya", "last_entry"]]


def rs(x) -> str:
    return f"Rs {x:,.0f}"


SAMPLE_ENTRIES = [
    ("Ali", "2 kilo cheeni, chai ki patti", 1200, 200, "Ali ko 1200 ka saman diya, 200 aaye"),
    ("Sara", "doodh, anday", 650, 0, "Sara ko 650 ka doodh aur anday diye"),
    ("Bilal", "atta 10 kilo", 1800, 1000, "Bilal ko 1800 ka atta diya, 1000 jama karwaye"),
    ("Ali", "", 0, 500, "Ali ne 500 wapas kiye"),
    ("Hamza", "ghee, chawal", 2400, 400, "Hamza ko 2400 ka ghee aur chawal, 400 cash mile"),
]

# ============================================================================
# Gemini (free tier) helpers
# ============================================================================

def api_key():
    return st.session_state.get("api_key") or ""


@st.cache_resource(show_spinner=False)
def gemini_client(key: str):
    from google import genai

    return genai.Client(api_key=key)


def _is_model_missing(msg: str) -> bool:
    return any(k in msg for k in ("404", "not found", "not_found", "is not supported", "deprecated", "no longer available"))


def _is_busy(msg: str) -> bool:
    return any(k in msg for k in ("429", "rate", "quota", "exhausted", "503", "unavailable", "overloaded"))


def call_gemini(contents, json_mode=False, retries=3):
    """Call Gemini. Retries with backoff on rate limits; falls back to the next model
    if the chosen one is retired, missing, or has no free quota."""
    from google.genai import types

    client = gemini_client(api_key())
    cfg = types.GenerateContentConfig(response_mime_type="application/json", temperature=0) if json_mode else None
    chosen = st.session_state.get("model", DEFAULT_MODEL)
    models = [chosen] + [m for m in MODEL_CHAIN if m != chosen]
    last_err = None
    for model in models:
        for attempt in range(retries):
            try:
                resp = client.models.generate_content(model=model, contents=contents, config=cfg)
                st.session_state.active_model = model
                return resp.text or ""
            except Exception as e:
                last_err = e
                msg = str(e).lower()
                if _is_model_missing(msg):
                    break  # try next model
                if _is_busy(msg):
                    if "limit: 0" in msg:  # model has no free-tier quota at all
                        break
                    time.sleep(2 * (attempt + 1) ** 2)  # 2s, 8s, 18s
                    continue
                raise
    raise RuntimeError(f"No Gemini model answered (busy, quota used up, or retired). Last error: {last_err}")


EXTRACT_PROMPT = """You are the bookkeeping assistant of a small Pakistani shop (kiryana store).
The shopkeeper describes one or more credit (udhaar) transactions in Urdu, Roman Urdu or English.

Return ONLY a JSON object of this shape:
{
  "transcript": "<what was said, written in Roman Urdu>",
  "entries": [
    {"customer": "<name in Roman script, capitalised>",
     "items": "<short description of goods, or empty string>",
     "total_amount": <number: value of goods given on credit, 0 if this is only a payment>,
     "paid_amount": <number: cash received from the customer now, 0 if none>}
  ]
}

Rules:
- Convert Urdu number words to digits: sau=100, dhai sau=250, hazaar=1000, dedh hazaar=1500, dhai hazaar=2500.
- "diya / diye / de diya" with goods means goods given (total_amount).
- "aaye / mile / jama / wapas kiye / ada kiye / X ne ... diye" means cash received (paid_amount).
- One sentence can contain several customers; make one entry per customer.
- If no customer name is said, use "Unknown".

Examples:
"Ali ko 500 ka saman diya, 200 aaye" -> {"transcript":"Ali ko 500 ka saman diya, 200 aaye","entries":[{"customer":"Ali","items":"saman","total_amount":500,"paid_amount":200}]}
"Bilal ne teen sau wapas kiye" -> {"transcript":"Bilal ne 300 wapas kiye","entries":[{"customer":"Bilal","items":"","total_amount":0,"paid_amount":300}]}
"علی کو 2 کلو چینی دی، 400 کی" -> {"transcript":"Ali ko 2 kilo cheeni di, 400 ki","entries":[{"customer":"Ali","items":"2 kilo cheeni","total_amount":400,"paid_amount":0}]}
"""


def parse_llm_json(text: str) -> dict:
    """Robustly pull a JSON object out of the model reply."""
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", text, flags=re.S)
        if not m:
            raise ValueError("The AI reply was not valid JSON.")
        data = json.loads(m.group(0))
    if isinstance(data, list):
        data = {"transcript": "", "entries": data}
    if "entries" not in data and "customer" in data:
        data = {"transcript": data.get("transcript", ""), "entries": [data]}
    clean = []
    for e in data.get("entries", []):
        try:
            total = abs(float(str(e.get("total_amount", 0) or 0).replace(",", "")))
            paid = abs(float(str(e.get("paid_amount", 0) or 0).replace(",", "")))
        except ValueError:
            continue
        if total == 0 and paid == 0:
            continue
        clean.append(
            {
                "customer": norm_name(e.get("customer") or "Unknown"),
                "items": str(e.get("items") or ""),
                "total_amount": total,
                "paid_amount": paid,
            }
        )
    return {"transcript": data.get("transcript", ""), "entries": clean}


def ai_parse_text(text: str) -> dict:
    reply = call_gemini([EXTRACT_PROMPT, f"Shopkeeper said: {text}"], json_mode=True)
    out = parse_llm_json(reply)
    out["transcript"] = out["transcript"] or text
    return out


def ai_parse_audio(audio_bytes: bytes, mime: str) -> dict:
    from google.genai import types

    reply = call_gemini(
        [
            EXTRACT_PROMPT,
            "The shopkeeper's voice note is attached. Transcribe it and extract the entries.",
            types.Part.from_bytes(data=audio_bytes, mime_type=mime),
        ],
        json_mode=True,
    )
    return parse_llm_json(reply)


# ============================================================================
# Offline fallbacks (no API key needed) — rule-based Roman Urdu parsing
# ============================================================================

PAY_HINTS = ("aaye", "aye", "aya", "mile", "mila", "jama", "wapas", "ada", "cash", "received", "paid")
ITEM_STOP = r"(?:diya|diye|di|de diya|liya|liye|li|,|$)"


def offline_parse(text: str) -> dict:
    t = text.strip()
    low = f" {t.lower()} "
    low = re.sub(r"(\d+)\s*k\b", lambda m: str(int(m.group(1)) * 1000), low)  # "2k" -> 2000
    nums = [float(n.replace(",", "")) for n in re.findall(r"\d[\d,]*(?:\.\d+)?", low)]
    m = re.match(r"\s*([A-Za-z\u0600-\u06FF]+)", t)
    customer = m.group(1) if m else "Unknown"
    total = paid = 0.0
    if not nums:
        return {"transcript": t, "entries": []}
    if " ko " in low:
        total = nums[0]
        paid = nums[1] if len(nums) > 1 else 0
    elif " ne " in low or any(h in low for h in PAY_HINTS):
        paid = nums[0]
    else:
        total = nums[0]
        paid = nums[1] if len(nums) > 1 else 0
    items = ""
    im = re.search(r"\d[\d,]*\s*(?:ka|ki|ke)\s+([a-z ]+?)\s*" + ITEM_STOP, low)
    if im and total:
        items = im.group(1).strip()
    return {
        "transcript": t,
        "entries": [{"customer": norm_name(customer), "items": items, "total_amount": total, "paid_amount": paid}],
    }


def offline_answer(question: str, bal: pd.DataFrame) -> str:
    if bal.empty:
        return "Abhi khata khaali hai. Pehle koi entry daalein."
    q = question.lower()
    for name in bal["customer"]:
        if name.lower() in q:
            row = bal[bal["customer"] == name].iloc[0]
            return (
                f"{name} ka baqaya {rs(row.baqaya)} hai "
                f"(kul udhaar {rs(row.total_udhaar)}, ada kiye {rs(row.total_paid)})."
            )
    if any(k in q for k in ("zyada", "ziada", "most", "sab se", "top")):
        top = bal.iloc[0]
        return f"Sab se zyada udhaar {top.customer} ka hai: {rs(top.baqaya)}."
    pending = bal[bal["baqaya"] > 0]
    return f"Kul baqaya {rs(pending['baqaya'].sum())} hai, {len(pending)} customers se lena hai."


def template_reminder(name: str, amount: float, shop: str) -> str:
    return (
        f"Assalam o Alaikum {name} sahab, umeed hai aap khairiyat se honge. "
        f"{shop} par aap ka {rs(amount)} baqaya hai. Jab suhoolat ho ada kar dijiye. "
        f"Shukriya, JazakAllah!"
    )


# ============================================================================
# AI features: ledger Q&A and reminders
# ============================================================================

def ledger_context(df: pd.DataFrame, bal: pd.DataFrame) -> str:
    b = bal[["customer", "total_udhaar", "total_paid", "baqaya", "last_entry"]].to_csv(index=False)
    recent = df.head(60)[["ts", "customer", "items", "total_amount", "paid_amount"]].to_csv(index=False)
    return f"CUSTOMER BALANCES (baqaya = udhaar - paid):\n{b}\nRECENT ENTRIES (newest first):\n{recent}"


def ai_answer(question: str, df: pd.DataFrame, bal: pd.DataFrame) -> str:
    prompt = (
        "You are the khata (credit ledger) assistant of a small shop. Answer the shopkeeper's question "
        "using ONLY the ledger data below. Reply briefly in the same language/script as the question "
        "(default Roman Urdu). Show amounts as 'Rs 1,200'. If the data does not contain the answer, say so.\n\n"
        f"{ledger_context(df, bal)}\nQUESTION: {question}"
    )
    return call_gemini([prompt]).strip()


def ai_reminder(name: str, amount: float, last: str, shop: str) -> str:
    prompt = (
        f"Write a short, polite, respectful WhatsApp reminder in Roman Urdu from the shop '{shop}' to customer "
        f"{name}, who owes {rs(amount)} (last transaction {last}). Warm tone, no pressure, max 3 sentences, "
        "one emoji at most. Return only the message text."
    )
    return call_gemini([prompt]).strip()


# ============================================================================
# UI
# ============================================================================

st.set_page_config(page_title="UdhaarBook", page_icon="📒", layout="wide")

st.markdown(
    """
    <style>
      .block-container {padding-top: 1.5rem;}
      div[data-testid="stMetric"] {background: rgba(16,185,129,0.08); border-radius: 12px; padding: 12px 16px;}
      .tagline {color: #6b7280; margin-top: -0.6rem;}
    </style>
    """,
    unsafe_allow_html=True,
)

for k, v in {"pending": None, "answer": "", "reminders": {}}.items():
    st.session_state.setdefault(k, v)

# ---------- Sidebar ----------
with st.sidebar:
    st.header("⚙️ Settings")
    # Server key (env var or Streamlit secrets) is never sent to the browser.
    server_key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or ""
    if not server_key:
        try:
            server_key = st.secrets.get("GEMINI_API_KEY", "")
        except Exception:
            server_key = ""
    if server_key:
        st.session_state.api_key = server_key
        st.caption("🔑 Gemini key loaded from the server")
    else:
        key_in = st.text_input(
            "Gemini API key (free)",
            type="password",
            help="Get one free at aistudio.google.com/apikey. Leave empty for offline mode.",
        )
        st.session_state.api_key = key_in.strip()
    opts = MODEL_CHAIN + ["Custom…"]
    pick = st.selectbox("Gemini model", opts, index=opts.index(DEFAULT_MODEL) if DEFAULT_MODEL in opts else 0,
                        help="Newest first. Auto-falls back to the next model if one fails.")
    st.session_state.model = st.text_input("Model ID", value=DEFAULT_MODEL) if pick == "Custom…" else pick
    shop_name = st.text_input("Dukaan ka naam", value="Madina General Store")

    if api_key():
        st.success("AI mode: voice + smart parsing ON")
        if st.session_state.get("active_model"):
            st.caption(f"Last answer from: `{st.session_state.active_model}`")
    else:
        st.warning("Offline mode: typed Roman Urdu only, no voice")

    st.divider()
    if st.button("📥 Load demo data (5 entries)", width="stretch"):
        for c, it, tot, pd_, raw in SAMPLE_ENTRIES:
            add_entry(c, it, tot, pd_, raw)
        st.toast("Demo entries added")
        st.rerun()
    with st.expander("Danger zone"):
        if st.button("🗑️ Clear whole khata", type="secondary"):
            clear_all()
            st.session_state.reminders = {}
            st.rerun()

# ---------- Header + dashboard ----------
st.title("📒 UdhaarBook")
st.markdown('<p class="tagline">Bol kar khata likhein — voice-first udhaar ledger for dukaandaar</p>',
            unsafe_allow_html=True)

df = load_entries()
bal = balances(df)
pending_bal = bal[bal["baqaya"] > 0]

m1, m2, m3, m4 = st.columns(4)
m1.metric("Kul baqaya (to collect)", rs(pending_bal["baqaya"].sum()) if not bal.empty else "Rs 0")
m2.metric("Customers with dues", len(pending_bal))
m3.metric("Total udhaar given", rs(df["total_amount"].sum()) if not df.empty else "Rs 0")
m4.metric("Entries", len(df))

tab_new, tab_dash, tab_ask, tab_rem, tab_all = st.tabs(
    ["🎙️ Nayi entry", "📊 Dashboard", "💬 Khata se poochein", "📩 Reminders", "📒 All entries"]
)

# ---------- Tab: new entry ----------
with tab_new:
    left, right = st.columns(2)
    with left:
        st.subheader("🎙️ Bol kar")
        audio = st.audio_input("Record: e.g. “Ali ko 500 ka saman diya, 200 aaye”", disabled=not api_key())
        upload = st.file_uploader(
            "…or upload a voice note (WhatsApp .ogg/.opus, .mp3, .m4a, .wav)",
            type=["ogg", "opus", "mp3", "m4a", "wav", "aac"],
            disabled=not api_key(),
        )
        if st.button("🧠 Voice samjho", type="primary", disabled=not api_key() or not (audio or upload)):
            src = audio or upload
            ext = (src.name.rsplit(".", 1)[-1] if getattr(src, "name", "") and "." in src.name else "wav").lower()
            mime = {
                "wav": "audio/wav", "mp3": "audio/mp3", "ogg": "audio/ogg", "opus": "audio/ogg",
                "m4a": "audio/mp4", "aac": "audio/aac",
            }.get(ext, "audio/wav")
            with st.spinner("Sun raha hoon…"):
                try:
                    st.session_state.pending = ai_parse_audio(src.getvalue(), mime)
                except Exception as e:
                    st.error(f"Voice samajh nahi aayi: {e}")
        if not api_key():
            st.caption("Voice needs a free Gemini key (sidebar). Typing works without it.")

    with right:
        st.subheader("⌨️ Likh kar")
        text = st.text_area(
            "Roman Urdu / Urdu / English",
            placeholder="Ali ko 500 ka saman diya, 200 aaye\nBilal ne 300 wapas kiye",
            height=110,
        )
        if st.button("🧠 Text samjho", disabled=not text.strip()):
            with st.spinner("Samajh raha hoon…"):
                try:
                    st.session_state.pending = ai_parse_text(text) if api_key() else offline_parse(text)
                except Exception as e:
                    st.warning(f"AI unavailable ({e}). Using offline parser.")
                    st.session_state.pending = offline_parse(text)

    p = st.session_state.pending
    if p is not None:
        st.divider()
        if p.get("transcript"):
            st.info(f"**Suna / samjha:** {p['transcript']}")
        if not p["entries"]:
            st.error("Koi amount ya customer nahi mila. Dobara bolein, jaise: “Ali ko 500 ka saman diya”.")
        else:
            st.markdown("**Check karein aur zaroorat ho to edit karein:**")
            edited = st.data_editor(
                pd.DataFrame(p["entries"]),
                num_rows="dynamic",
                width="stretch",
                column_config={
                    "customer": st.column_config.TextColumn("Customer", required=True),
                    "items": st.column_config.TextColumn("Items"),
                    "total_amount": st.column_config.NumberColumn("Udhaar (Rs)", min_value=0, step=10),
                    "paid_amount": st.column_config.NumberColumn("Paid (Rs)", min_value=0, step=10),
                },
                key="editor",
            )
            c1, c2 = st.columns([1, 5])
            if c1.button("✅ Save", type="primary"):
                saved = 0
                for _, r in edited.iterrows():
                    name = str(r.get("customer") or "").strip()
                    tot = float(r.get("total_amount") or 0)
                    paid = float(r.get("paid_amount") or 0)
                    if name and (tot or paid):
                        add_entry(name, r.get("items", ""), tot, paid, p.get("transcript", ""))
                        saved += 1
                st.session_state.pending = None
                st.toast(f"{saved} entr{'y' if saved == 1 else 'ies'} saved ✅")
                st.rerun()
            if c2.button("✖️ Cancel"):
                st.session_state.pending = None
                st.rerun()

# ---------- Tab: dashboard ----------
with tab_dash:
    if bal.empty:
        st.info("Khata khaali hai. Sidebar se **Load demo data** dabayein ya nayi entry daalein.")
    else:
        a, b = st.columns([3, 2])
        with a:
            st.subheader("Top 3 baqaya")
            top3 = pending_bal.head(3).set_index("customer")["baqaya"]
            if top3.empty:
                st.success("Sab ka hisaab saaf hai! 🎉")
            else:
                st.bar_chart(top3, color="#10b981", horizontal=True)
        with b:
            st.subheader("Customer balances")
            st.dataframe(
                bal,
                hide_index=True,
                width="stretch",
                column_config={
                    "customer": "Customer",
                    "total_udhaar": st.column_config.NumberColumn("Udhaar", format="Rs %d"),
                    "total_paid": st.column_config.NumberColumn("Paid", format="Rs %d"),
                    "baqaya": st.column_config.NumberColumn("Baqaya", format="Rs %d"),
                    "last_entry": "Last entry",
                },
            )

# ---------- Tab: ask the ledger ----------
with tab_ask:
    st.subheader("💬 Apne khate se poochein")
    examples = ["Ali ka kitna baqaya hai?", "Sab se zyada udhaar kis ka hai?", "Kul kitna paisa lena hai?"]
    ex_cols = st.columns(len(examples))
    for col, ex in zip(ex_cols, examples):
        if col.button(ex, width="stretch"):
            st.session_state.q = ex
    q = st.text_input("Sawaal", key="q", placeholder="Hamza ne ab tak kitna diya?")
    if st.button("Poochein", type="primary", disabled=not q.strip()):
        with st.spinner("Hisaab dekh raha hoon…"):
            try:
                st.session_state.answer = ai_answer(q, df, bal) if api_key() and not df.empty else offline_answer(q, bal)
            except Exception as e:
                st.warning(f"AI unavailable ({e}). Offline answer:")
                st.session_state.answer = offline_answer(q, bal)
    if st.session_state.answer:
        st.success(st.session_state.answer)

# ---------- Tab: reminders ----------
with tab_rem:
    st.subheader("📩 WhatsApp reminders")
    if pending_bal.empty:
        st.info("Kisi ka baqaya nahi hai.")
    else:
        use_ai = st.toggle("AI se personal message likhwayein", value=bool(api_key()), disabled=not api_key())
        if st.button("✍️ Generate reminders", type="primary"):
            msgs = {}
            with st.spinner("Messages likh raha hoon…"):
                for _, r in pending_bal.iterrows():
                    try:
                        msgs[r.customer] = (
                            ai_reminder(r.customer, r.baqaya, r.last_entry, shop_name)
                            if use_ai
                            else template_reminder(r.customer, r.baqaya, shop_name)
                        )
                    except Exception:
                        msgs[r.customer] = template_reminder(r.customer, r.baqaya, shop_name)
            st.session_state.reminders = msgs
        for _, r in pending_bal.iterrows():
            msg = st.session_state.reminders.get(r.customer)
            if not msg:
                continue
            with st.container(border=True):
                st.markdown(f"**{r.customer}** · baqaya {rs(r.baqaya)}")
                st.code(msg, language=None, wrap_lines=True)
                st.link_button("Open in WhatsApp", "https://wa.me/?text=" + urllib.parse.quote(msg))

# ---------- Tab: all entries ----------
with tab_all:
    st.subheader("📒 Saari entries")
    if df.empty:
        st.info("Abhi koi entry nahi.")
    else:
        st.dataframe(
            df.rename(columns={"ts": "time", "total_amount": "udhaar", "paid_amount": "paid", "raw_text": "said"}),
            hide_index=True,
            width="stretch",
        )
        c1, c2, c3 = st.columns([2, 1, 2])
        del_id = c1.selectbox("Entry ID to delete", df["id"].tolist())
        if c2.button("Delete"):
            delete_entry(del_id)
            st.rerun()
        c3.download_button(
            "⬇️ Download CSV", df.to_csv(index=False).encode("utf-8"), "udhaarbook_khata.csv", "text/csv"
        )
