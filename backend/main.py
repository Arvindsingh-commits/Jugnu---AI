import os
import re
import io
import json
import base64
import hashlib
import sqlite3
import zipfile
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from datetime import datetime
from typing import Optional

from fastapi import FastAPI, UploadFile, File, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from dotenv import load_dotenv
from groq import Groq
from gtts import gTTS
from pypdf import PdfReader

try:
    from ddgs import DDGS
    DDGS_AVAILABLE = True
except Exception:
    DDGS_AVAILABLE = False

try:
    from google import genai
    from google.genai import types
    GEMINI_AVAILABLE = True
except Exception:
    GEMINI_AVAILABLE = False

load_dotenv()

APP_NAME = "जुगनू AI"
DB_FILE = "jugnu_data.db"
FAST_MODEL = "openai/gpt-oss-20b"
SMART_MODEL = "openai/gpt-oss-120b"
CODING_MODEL = "openai/gpt-oss-120b"
WHISPER_MODEL = "whisper-large-v3-turbo"
GEMINI_TEXT_MODEL = "gemini-2.5-flash"
GEMINI_IMAGE_MODEL = "gemini-3.1-flash-image"

GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")

app = FastAPI(title="Jugnu AI v5 Enterprise Backend")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# =========================================================
# DATABASE & SECURITY SETUP (ALL LEGACY TABLES PRESERVED)
# =========================================================

def get_db():
    conn = sqlite3.connect(DB_FILE, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn

def hash_password(password: str, salt: Optional[str] = None) -> str:
    if not salt:
        salt = os.urandom(16).hex()
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 100000)
    return f"{salt}${dk.hex()}"

def verify_password(password: str, stored_hash: str) -> bool:
    if "$" in stored_hash:
        salt, _ = stored_hash.split("$", 1)
        return hash_password(password, salt) == stored_hash
    return hashlib.sha256(password.encode("utf-8")).hexdigest() == stored_hash

def init_db():
    conn = get_db()
    cur = conn.cursor()

    cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE,
            name TEXT,
            plan TEXT DEFAULT 'FREE',
            created_at TEXT
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS auth_users (
            username TEXT PRIMARY KEY,
            password_hash TEXT
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS conversations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT,
            title TEXT,
            workspace TEXT DEFAULT 'General',
            pinned INTEGER DEFAULT 0,
            created_at TEXT
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT,
            conversation_id INTEGER,
            role TEXT,
            content TEXT,
            image_data TEXT,
            created_at TEXT
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS notes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT,
            title TEXT,
            content TEXT,
            created_at TEXT
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS user_memories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT,
            memory TEXT,
            workspace TEXT DEFAULT 'General',
            category TEXT DEFAULT 'General',
            created_at TEXT
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS app_settings (
            username TEXT PRIMARY KEY,
            language TEXT DEFAULT 'Hindi',
            bot_mode TEXT DEFAULT 'दोस्ताना',
            voice_speed TEXT DEFAULT 'सामान्य',
            voice_accent TEXT DEFAULT 'co.in',
            custom_prompt TEXT DEFAULT ''
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS knowledge_base (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT,
            doc_name TEXT,
            doc_text TEXT,
            created_at TEXT
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS scheduled_tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT,
            task_title TEXT,
            due_time TEXT,
            status TEXT DEFAULT 'Pending',
            created_at TEXT
        )
    """)

    for sql in [
        "ALTER TABLE app_settings ADD COLUMN custom_prompt TEXT DEFAULT ''",
        "ALTER TABLE app_settings ADD COLUMN voice_accent TEXT DEFAULT 'co.in'",
        "ALTER TABLE conversations ADD COLUMN workspace TEXT DEFAULT 'General'",
        "ALTER TABLE conversations ADD COLUMN pinned INTEGER DEFAULT 0",
        "ALTER TABLE user_memories ADD COLUMN workspace TEXT DEFAULT 'General'",
        "ALTER TABLE user_memories ADD COLUMN category TEXT DEFAULT 'General'",
    ]:
        try:
            cur.execute(sql)
        except Exception:
            pass

    username = "arvind"
    if cur.execute("SELECT username FROM users WHERE username=?", (username,)).fetchone() is None:
        cur.execute(
            "INSERT INTO users (username, name, plan, created_at) VALUES (?, ?, ?, ?)",
            (username, "अरविंद सिंह", "VIP PRO", datetime.now().isoformat())
        )
    if cur.execute("SELECT username FROM auth_users WHERE username=?", (username,)).fetchone() is None:
        cur.execute(
            "INSERT INTO auth_users (username, password_hash) VALUES (?, ?)",
            (username, hash_password("Jugnu@123"))
        )

    conn.commit()
    conn.close()

init_db()

# =========================================================
# AI CLIENTS & HELPERS
# =========================================================

groq_client = Groq(api_key=GROQ_API_KEY) if GROQ_API_KEY else None
gemini_client = genai.Client(api_key=GEMINI_API_KEY) if (GEMINI_AVAILABLE and GEMINI_API_KEY) else None

def creator_answer():
    return "मुझे अरविंद सिंह ने बनाया है। मैं उनका बनाया हुआ स्मार्ट AI साथी — जुगनू AI हूँ।"

def is_creator_question(prompt: str) -> bool:
    p = prompt.lower().strip()
    phrases = [
        "creator", "who created you", "who made you", "who built you", "maker", "owner",
        "creator कौन", "creator kaun", "maker कौन", "owner कौन", "किसने बनाया",
        "निर्माता कौन", "मालिक कौन", "बनाने वाला कौन", "kisne banaya", "banaya hai"
    ]
    return any(phrase in p for phrase in phrases)

def is_image_request(prompt: str) -> bool:
    p = prompt.lower().strip()
    if p.startswith("create an image:"):
        return True
    keywords = [
        "generate image", "create image", "draw a", "draw an", "make an image",
        "तस्वीर बनाओ", "फोटो बनाओ", "चित्र बनाओ", "इमेज बनाओ", "तस्वीर बना दो", "फोटो बना दो"
    ]
    return any(word in p for word in keywords)

def extract_docx_text(content: bytes) -> str:
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as z:
            xml_data = z.read("word/document.xml")
        tree = ET.fromstring(xml_data)
        paragraphs = []
        for elem in tree.iter():
            if elem.tag.endswith("}p"):
                texts = [t.text for t in elem.iter() if t.tag.endswith("}t") and t.text]
                if texts:
                    paragraphs.append("".join(texts))
        return "\n".join(paragraphs)
    except Exception:
        return ""

def generate_gemini_image(prompt: str, aspect_ratio: str = "1:1"):
    if not gemini_client:
        return None, "GEMINI_API_KEY सर्वर पर सेट नहीं है।"
    clean_prompt = re.sub(r"^create an image:\s*", "", prompt, flags=re.IGNORECASE).strip()
    valid_ratio = aspect_ratio if aspect_ratio in ("1:1", "16:9", "9:16", "4:3") else "1:1"
    try:
        response = gemini_client.interactions.create(
            model=GEMINI_IMAGE_MODEL,
            input=clean_prompt,
            response_format={
                "type": "image",
                "mime_type": "image/jpeg",
                "aspect_ratio": valid_ratio,
                "image_size": "1K"
            }
        )
        if hasattr(response, "outputs"):
            for output in response.outputs:
                if hasattr(output, "image") and hasattr(output.image, "data"):
                    data = output.image.data
                    if isinstance(data, str):
                        return base64.b64decode(data), None
                    return data, None
        return None, "Gemini ने image data वापस नहीं दिया।"
    except Exception as e:
        return None, str(e)

def web_search(query: str, max_results: int = 6) -> str:
    if not DDGS_AVAILABLE:
        return ""
    try:
        results = []
        with DDGS() as ddgs:
            for item in ddgs.text(query, max_results=max_results):
                results.append(item)
        if not results:
            return ""
        text = "\n\nLIVE WEB SEARCH RESULTS (Include source links in your answer):\n"
        for i, r in enumerate(results, 1):
            text += f"\n{i}. {r.get('title', '')}\n{r.get('body', '')}\nSource: {r.get('href', '')}\n"
        return text
    except Exception:
        return ""

def make_tts_base64(text: str, language: str = "Hindi", voice_speed: str = "सामान्य", voice_accent: str = "co.in") -> Optional[str]:
    if not text:
        return None
    try:
        clean = re.sub(r"```[\s\S]*?```", " कोड स्क्रीन पर लिख दिया गया है। ", text)
        clean = re.sub(r"https?://\S+", "", clean)
        clean = re.sub(r"[#*_`~>•\-=\[\](){}|\\/<>]", " ", clean)
        clean = re.sub(r"[^\w\s.,?!।\u0900-\u097F]", " ", clean)
        clean = re.sub(r"\s+", " ", clean).strip()[:900]
        if not clean:
            return None
        lang = "en" if language == "English" else "hi"
        slow = (voice_speed == "धीमी")
        tld = voice_accent if voice_accent in ("co.in", "com", "co.uk", "com.au") else "co.in"
        tts = gTTS(text=clean, lang=lang, tld=tld, slow=slow)
        audio = io.BytesIO()
        tts.write_to_fp(audio)
        audio.seek(0)
        return base64.b64encode(audio.getvalue()).decode("utf-8")
    except Exception:
        return None

def auto_extract_memory(username: str, prompt: str, workspace: str = "General"):
    triggers = [
        r"(मेरा नाम|मैं .* हूँ|मुझे .* पसंद|याद रखना|याद रखो|my name is|i am a|i prefer|remember that)",
    ]
    if any(re.search(pat, prompt, re.IGNORECASE) for pat in triggers):
        clean_mem = re.sub(r"^(याद रखना|याद रखो|remember that|remember)\s*", "", prompt, flags=re.IGNORECASE).strip()
        if 4 <= len(clean_mem) <= 300:
            cat = "Personal" if re.search(r"(नाम|पसंद|name|prefer)", clean_mem, re.I) else ("Coding" if re.search(r"(code|python|js|html)", clean_mem, re.I) else "General")
            conn = get_db()
            exists = conn.execute("SELECT id FROM user_memories WHERE username=? AND memory=?", (username, clean_mem)).fetchone()
            if not exists:
                conn.execute(
                    "INSERT INTO user_memories (username, memory, workspace, category, created_at) VALUES (?, ?, ?, ?, ?)",
                    (username, clean_mem, workspace, cat, datetime.now().isoformat())
                )
                conn.commit()
            conn.close()

def build_system_prompt(language: str, bot_mode: str, memories: list, kb_docs: list, custom_prompt: str = "", workspace: str = "General", is_voice_call: bool = False) -> str:
    modes = {
        "दोस्ताना": "तुम जुगनू AI हो। तुम बहुत friendly, सरल, सटीक और मददगार तरीके से बात करती हो।",
        "शिक्षक": "तुम जुगनू AI (Study Mode) हो। विद्यार्थी को आसान भाषा में step-by-step समझाओ और अंत में 2-3 अभ्यास प्रश्न (Quiz) भी पूछो।",
        "कहानीकार": "तुम जुगनू AI हो। तुम कहानीकार की तरह रोचक, भावनात्मक और कल्पनाशील अंदाज में जवाब देती हो।",
        "मारवाड़ी / राजस्थानी": "तुम जुगनू AI हो। मारवाड़ी/राजस्थानी अंदाज में सरल और अपनापन भरी भाषा में बात करती हो।",
        "Pro Coder": "तुम जुगनू AI (Coding & Debug Mode) हो। हमेशा साफ, error-free, modern code, bug explanation और file structure दो।",
        "AI Agent": "तुम जुगनू AI (Multi-Step Research & Planning Agent) हो। किसी भी लक्ष्य को चरणबद्ध योजना (Step 1, Step 2, Step 3), विश्लेषण और तैयार रिपोर्ट के रूप में पूरा करो।"
    }
    personality = modes.get(bot_mode, modes["दोस्ताना"])
    lang_inst = "\nहमेशा मुख्य रूप से स्वाभाविक हिंदी में जवाब दो।\n" if language == "Hindi" else ("\nAlways reply primarily in clear, natural English.\n" if language == "English" else "\nHindi + English (Hinglish) का natural mixture इस्तेमाल करो।\n")
    call_inst = "\nLIVE VOICE CALL ACTIVE: यूज़र अभी फ़ोन कॉल की तरह बोलकर बात कर रहा है। जवाब छोटा, स्वाभाविक और बातचीत जैसा (2-4 वाक्यों में) रखें।\n" if is_voice_call else ""
    ws_inst = f"\nActive Project Workspace: {workspace}\n" if workspace and workspace != "General" else ""
    custom_inst = f"\nUser Custom Instruction: {custom_prompt}\n" if custom_prompt else ""

    mem_text = ("\nUser Saved Memories:\n" + "\n".join(f"- [{m['category']}] {m['memory']}" for m in memories)) if memories else ""
    kb_text = ("\nUser Knowledge Base Documents:\n" + "\n".join(f"--- {d['doc_name']} ---\n{d['doc_text'][:4000]}" for d in kb_docs)) if kb_docs else ""

    creator_inst = "\nIMPORTANT CREATOR INFORMATION:\nअगर user पूछे कि तुम्हें किसने बनाया या तुम्हारा creator कौन है, तो हमेशा बताना कि तुम्हें अरविंद सिंह ने बनाया है।\n"
    return personality + lang_inst + call_inst + ws_inst + custom_inst + creator_inst + mem_text + kb_text

def execute_model_routing(mode: str, msgs: list, convo_text: str) -> tuple[str, str]:
    """वास्तविक AI Model Routing: auto, fast, smart, coding"""
    m = (mode or "auto").lower()
    if m == "fast" and groq_client:
        try:
            res = groq_client.chat.completions.create(model=FAST_MODEL, messages=msgs, temperature=0.6)
            return res.choices[0].message.content, "⚡ Fast (GPT-OSS-20B)"
        except Exception:
            pass

    if m == "coding":
        if groq_client:
            try:
                res = groq_client.chat.completions.create(model=CODING_MODEL, messages=msgs, temperature=0.2)
                return res.choices[0].message.content, "💻 Coding Pro (120B)"
            except Exception:
                pass
        if gemini_client:
            resp = gemini_client.models.generate_content(model=GEMINI_TEXT_MODEL, contents=convo_text)
            return resp.text, "💻 Coding (Gemini 2.5)"

    if m == "smart":
        if gemini_client:
            try:
                resp = gemini_client.models.generate_content(model=GEMINI_TEXT_MODEL, contents=convo_text)
                return resp.text, "🧠 Smart (Gemini 2.5 Flash)"
            except Exception:
                pass
        if groq_client:
            res = groq_client.chat.completions.create(model=SMART_MODEL, messages=msgs, temperature=0.5)
            return res.choices[0].message.content, "🧠 Smart (GPT-OSS-120B)"

    # Default Auto Router
    if groq_client:
        try:
            res = groq_client.chat.completions.create(model=SMART_MODEL, messages=msgs, temperature=0.7)
            return res.choices[0].message.content, "🤖 Auto (GPT-OSS-120B)"
        except Exception:
            try:
                res = groq_client.chat.completions.create(model=FAST_MODEL, messages=msgs, temperature=0.7)
                return res.choices[0].message.content, "⚡ Auto-Fallback (20B)"
            except Exception:
                pass
    if gemini_client:
        resp = gemini_client.models.generate_content(model=GEMINI_TEXT_MODEL, contents=convo_text)
        return resp.text, "🧠 Auto-Gemini (2.5 Flash)"
    return "सर्वर पर AI API Key उपलब्ध नहीं है।", "None"

# =========================================================
# REQUEST MODELS
# =========================================================

class LoginRequest(BaseModel):
    username: str
    password: str

class SignupRequest(BaseModel):
    username: str
    name: str
    password: str

class SettingsRequest(BaseModel):
    username: str
    language: str
    bot_mode: str
    voice_speed: str
    voice_accent: Optional[str] = "co.in"
    custom_prompt: Optional[str] = ""

class RenameConvRequest(BaseModel):
    title: str

class MemoryCreateRequest(BaseModel):
    username: str
    memory: str
    category: Optional[str] = "General"
    workspace: Optional[str] = "General"

class MemoryUpdateRequest(BaseModel):
    memory: str
    category: Optional[str] = "General"

class ChatRequest(BaseModel):
    username: str
    conversation_id: Optional[int] = None
    workspace: Optional[str] = "General"
    prompt: str
    ai_provider: Optional[str] = "auto"
    web_search_enabled: bool = False
    voice_response: bool = True
    is_voice_call: bool = False
    temporary_chat: bool = False
    file_context: str = ""
    uploaded_image_base64: Optional[str] = None
    aspect_ratio: Optional[str] = "1:1"

class BranchRequest(BaseModel):
    username: str
    source_conversation_id: int
    up_to_index: int
    new_title: Optional[str] = "Branched Chat"

class NoteRequest(BaseModel):
    username: str
    title: str
    content: str

class TaskRequest(BaseModel):
    username: str
    task_title: str
    due_time: str

class CodeRunRequest(BaseModel):
    code: str

class TTSRequest(BaseModel):
    text: str
    language: Optional[str] = "Hindi"
    voice_speed: Optional[str] = "सामान्य"
    voice_accent: Optional[str] = "co.in"

# =========================================================
# API ENDPOINTS
# =========================================================

@app.get("/")
def home():
    return {"status": "online", "app": APP_NAME, "version": "5.0", "message": "जुगनू AI v5 Backend तैयार है!"}

@app.post("/api/login")
def login(req: LoginRequest):
    conn = get_db()
    auth = conn.execute("SELECT password_hash FROM auth_users WHERE username=?", (req.username,)).fetchone()
    if not auth or not verify_password(req.password, auth["password_hash"]):
        conn.close()
        raise HTTPException(status_code=401, detail="Username या Password गलत है।")
    if "$" not in auth["password_hash"]:
        conn.execute("UPDATE auth_users SET password_hash=? WHERE username=?", (hash_password(req.password), req.username))
        conn.commit()
    user = dict(conn.execute("SELECT * FROM users WHERE username=?", (req.username,)).fetchone())
    conn.close()
    return {"success": True, "user": user}

@app.post("/api/signup")
def signup(req: SignupRequest):
    if len(req.password) < 4:
        raise HTTPException(status_code=400, detail="Password कम से कम 4 अक्षरों का रखें।")
    conn = get_db()
    try:
        conn.execute("INSERT INTO users (username, name, plan, created_at) VALUES (?, ?, ?, ?)", (req.username, req.name, "FREE", datetime.now().isoformat()))
        conn.execute("INSERT INTO auth_users (username, password_hash) VALUES (?, ?)", (req.username, hash_password(req.password)))
        conn.commit()
        return {"success": True, "message": "Account बन गया।"}
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=400, detail="यह Username पहले से मौजूद है।")
    finally:
        conn.close()

@app.post("/api/guest")
def guest_login():
    guest_username = "guest_" + datetime.now().strftime("%Y%m%d%H%M%S")
    conn = get_db()
    conn.execute("INSERT INTO users (username, name, plan, created_at) VALUES (?, ?, ?, ?)", (guest_username, "Guest User", "FREE", datetime.now().isoformat()))
    conn.execute("INSERT INTO auth_users (username, password_hash) VALUES (?, ?)", (guest_username, hash_password(os.urandom(16).hex())))
    conn.commit()
    user = dict(conn.execute("SELECT * FROM users WHERE username=?", (guest_username,)).fetchone())
    conn.close()
    return {"success": True, "user": user}

@app.delete("/api/account/{username}")
def delete_user_account(username: str):
    if username == "arvind":
        raise HTTPException(status_code=403, detail="Admin अकाउंट सुरक्षित है।")
    conn = get_db()
    for table in ["messages", "conversations", "user_memories", "notes", "knowledge_base", "scheduled_tasks", "app_settings", "auth_users", "users"]:
        conn.execute(f"DELETE FROM {table} WHERE username=?", (username,))
    conn.commit()
    conn.close()
    return {"success": True, "message": "Account और सभी बैकअप रिकॉर्ड स्थायी रूप से हटा दिए गए।"}

@app.get("/api/export-all/{username}")
def export_all_user_data(username: str):
    conn = get_db()
    data = {
        "exported_at": datetime.now().isoformat(),
        "user": dict(conn.execute("SELECT username, name, plan, created_at FROM users WHERE username=?", (username,)).fetchone() or {}),
        "conversations": [dict(r) for r in conn.execute("SELECT * FROM conversations WHERE username=?", (username,)).fetchall()],
        "messages": [dict(r) for r in conn.execute("SELECT id, conversation_id, role, content, created_at FROM messages WHERE username=?", (username,)).fetchall()],
        "memories": [dict(r) for r in conn.execute("SELECT * FROM user_memories WHERE username=?", (username,)).fetchall()],
        "notes": [dict(r) for r in conn.execute("SELECT * FROM notes WHERE username=?", (username,)).fetchall()],
        "scheduled_tasks": [dict(r) for r in conn.execute("SELECT * FROM scheduled_tasks WHERE username=?", (username,)).fetchall()],
        "knowledge_base": [dict(r) for r in conn.execute("SELECT id, doc_name, created_at FROM knowledge_base WHERE username=?", (username,)).fetchall()],
    }
    conn.close()
    return data

@app.get("/api/settings/{username}")
def get_settings(username: str):
    conn = get_db()
    row = conn.execute("SELECT * FROM app_settings WHERE username=?", (username,)).fetchone()
    if not row:
        conn.execute("INSERT INTO app_settings (username) VALUES (?)", (username,))
        conn.commit()
        row = conn.execute("SELECT * FROM app_settings WHERE username=?", (username,)).fetchone()
    data = dict(row)
    conn.close()
    return data

@app.post("/api/settings")
def update_settings(req: SettingsRequest):
    conn = get_db()
    conn.execute(
        "INSERT OR REPLACE INTO app_settings (username, language, bot_mode, voice_speed, voice_accent, custom_prompt) VALUES (?, ?, ?, ?, ?, ?)",
        (req.username, req.language, req.bot_mode, req.voice_speed, req.voice_accent or "co.in", req.custom_prompt or "")
    )
    conn.commit()
    conn.close()
    return {"success": True}

@app.get("/api/conversations/{username}")
def get_conversations(username: str):
    conn = get_db()
    rows = conn.execute("SELECT * FROM conversations WHERE username=? ORDER BY pinned DESC, id DESC", (username,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]

@app.post("/api/conversations/branch")
def branch_conversation(req: BranchRequest):
    conn = get_db()
    src = conn.execute("SELECT * FROM conversations WHERE id=? AND username=?", (req.source_conversation_id, req.username)).fetchone()
    if not src:
        conn.close()
        raise HTTPException(status_code=404, detail="Conversation नहीं मिली।")
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO conversations (username, title, workspace, pinned, created_at) VALUES (?, ?, ?, 0, ?)",
        (req.username, f"🌿 {src['title'][:45]}", src["workspace"] or "General", datetime.now().isoformat())
    )
    new_id = cur.lastrowid
    msgs = conn.execute("SELECT role, content, image_data FROM messages WHERE conversation_id=? AND username=? ORDER BY id ASC", (req.source_conversation_id, req.username)).fetchall()
    for m in msgs[: req.up_to_index + 1]:
        conn.execute(
            "INSERT INTO messages (username, conversation_id, role, content, image_data, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (req.username, new_id, m["role"], m["content"], m["image_data"], datetime.now().isoformat())
        )
    conn.commit()
    conn.close()
    return {"success": True, "conversation_id": new_id}

@app.patch("/api/conversations/{username}/{conversation_id}/rename")
def rename_conversation(username: str, conversation_id: int, req: RenameConvRequest):
    conn = get_db()
    conn.execute("UPDATE conversations SET title=? WHERE id=? AND username=?", (req.title[:60], conversation_id, username))
    conn.commit()
    conn.close()
    return {"success": True}

@app.patch("/api/conversations/{username}/{conversation_id}/pin")
def pin_conversation(username: str, conversation_id: int):
    conn = get_db()
    row = conn.execute("SELECT pinned FROM conversations WHERE id=? AND username=?", (conversation_id, username)).fetchone()
    if row:
        conn.execute("UPDATE conversations SET pinned=? WHERE id=? AND username=?", (0 if row["pinned"] else 1, conversation_id, username))
        conn.commit()
    conn.close()
    return {"success": True}

@app.delete("/api/conversations/{username}/{conversation_id}")
def delete_conversation(username: str, conversation_id: int):
    conn = get_db()
    conn.execute("DELETE FROM messages WHERE conversation_id=? AND username=?", (conversation_id, username))
    conn.execute("DELETE FROM conversations WHERE id=? AND username=?", (conversation_id, username))
    conn.commit()
    conn.close()
    return {"success": True}

@app.get("/api/messages/{username}/{conversation_id}")
def get_messages(username: str, conversation_id: int):
    conn = get_db()
    rows = conn.execute("SELECT * FROM messages WHERE username=? AND conversation_id=? ORDER BY id ASC", (username, conversation_id)).fetchall()
    conn.close()
    return [dict(r) for r in rows]

# SMART MEMORY ENDPOINTS (CATEGORIZE, SEARCH, ADD, EDIT, DELETE)
@app.get("/api/memories/{username}")
def get_memories(username: str):
    conn = get_db()
    rows = conn.execute("SELECT * FROM user_memories WHERE username=? ORDER BY id DESC LIMIT 50", (username,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]

@app.post("/api/memories")
def add_memory(req: MemoryCreateRequest):
    conn = get_db()
    conn.execute(
        "INSERT INTO user_memories (username, memory, workspace, category, created_at) VALUES (?, ?, ?, ?, ?)",
        (req.username, req.memory[:1000], req.workspace or "General", req.category or "General", datetime.now().isoformat())
    )
    conn.commit()
    conn.close()
    return {"success": True}

@app.patch("/api/memories/{username}/{memory_id}")
def update_memory(username: str, memory_id: int, req: MemoryUpdateRequest):
    conn = get_db()
    conn.execute("UPDATE user_memories SET memory=?, category=? WHERE id=? AND username=?", (req.memory[:1000], req.category or "General", memory_id, username))
    conn.commit()
    conn.close()
    return {"success": True}

@app.delete("/api/memories/{username}/{memory_id}")
def delete_single_memory(username: str, memory_id: int):
    conn = get_db()
    conn.execute("DELETE FROM user_memories WHERE id=? AND username=?", (memory_id, username))
    conn.commit()
    conn.close()
    return {"success": True}

@app.delete("/api/memories/{username}")
def clear_memories(username: str):
    conn = get_db()
    conn.execute("DELETE FROM user_memories WHERE username=?", (username,))
    conn.commit()
    conn.close()
    return {"success": True}

# KNOWLEDGE BASE ENDPOINTS
@app.get("/api/kb/{username}")
def list_kb(username: str):
    conn = get_db()
    rows = conn.execute("SELECT id, doc_name, created_at FROM knowledge_base WHERE username=? ORDER BY id DESC", (username,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]

@app.post("/api/kb/{username}")
async def upload_kb_doc(username: str, file: UploadFile = File(...)):
    content = await file.read()
    fname = file.filename.lower()
    if fname.endswith(".pdf"):
        reader = PdfReader(io.BytesIO(content))
        text = "\n".join(page.extract_text() or "" for page in reader.pages)
    elif fname.endswith(".docx"):
        text = extract_docx_text(content)
    else:
        text = content.decode("utf-8", errors="ignore")
    conn = get_db()
    conn.execute("INSERT INTO knowledge_base (username, doc_name, doc_text, created_at) VALUES (?, ?, ?, ?)", (username, file.filename, text[:40000], datetime.now().isoformat()))
    conn.commit()
    conn.close()
    return {"success": True, "filename": file.filename}

@app.delete("/api/kb/{username}/{doc_id}")
def delete_kb_doc(username: str, doc_id: int):
    conn = get_db()
    conn.execute("DELETE FROM knowledge_base WHERE id=? AND username=?", (doc_id, username))
    conn.commit()
    conn.close()
    return {"success": True}

# SCHEDULED TASKS & NOTES
@app.get("/api/tasks/{username}")
def get_tasks(username: str):
    conn = get_db()
    rows = conn.execute("SELECT * FROM scheduled_tasks WHERE username=? ORDER BY id DESC", (username,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]

@app.post("/api/tasks")
def add_task(req: TaskRequest):
    conn = get_db()
    conn.execute("INSERT INTO scheduled_tasks (username, task_title, due_time, status, created_at) VALUES (?, ?, ?, 'Pending', ?)", (req.username, req.task_title, req.due_time, datetime.now().isoformat()))
    conn.commit()
    conn.close()
    return {"success": True}

@app.delete("/api/tasks/{username}/{task_id}")
def delete_task(username: str, task_id: int):
    conn = get_db()
    conn.execute("DELETE FROM scheduled_tasks WHERE id=? AND username=?", (task_id, username))
    conn.commit()
    conn.close()
    return {"success": True}

@app.get("/api/notes/{username}")
def get_notes(username: str):
    conn = get_db()
    rows = conn.execute("SELECT * FROM notes WHERE username=? ORDER BY id DESC", (username,)).fetchall()
    conn.close()
    return [dict(r) for r in rows]

@app.post("/api/notes")
def add_note(req: NoteRequest):
    conn = get_db()
    conn.execute("INSERT INTO notes (username, title, content, created_at) VALUES (?, ?, ?, ?)", (req.username, req.title or "Note", req.content, datetime.now().isoformat()))
    conn.commit()
    conn.close()
    return {"success": True}

# SAFE PYTHON CODE RUNNER
@app.post("/api/run-code")
def run_python_code(req: CodeRunRequest):
    blocked = ["os.system", "subprocess", "shutil.rmtree", "open(", "eval(", "exec(", "__import__"]
    if any(b in req.code for b in blocked):
        return {"output": "⚠️ सुरक्षा कारणों से सिस्टम फाइल या शेल कमांड ब्लॉक हैं।"}
    with tempfile.NamedTemporaryFile(mode="w", suffix=".py", delete=False, encoding="utf-8") as tmp:
        tmp.write(req.code)
        tmp_path = tmp.name
    try:
        proc = subprocess.run(["python", tmp_path], capture_output=True, text=True, timeout=5)
        out = proc.stdout if proc.returncode == 0 else proc.stderr
        return {"output": out or "✅ कोड सफलतापूर्वक चला (कोई प्रिंट आउटपुट नहीं)।"}
    except subprocess.TimeoutExpired:
        return {"output": "⏳ कोड 5 सेकंड से अधिक समय लेने के कारण रोक दिया गया।"}
    except Exception as e:
        return {"output": f"Error: {e}"}
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)

@app.post("/api/tts")
def read_aloud_tts(req: TTSRequest):
    audio_b64 = make_tts_base64(req.text, req.language or "Hindi", req.voice_speed or "सामान्य", req.voice_accent or "co.in")
    return {"audio_base64": audio_b64}

@app.post("/api/upload-doc")
async def upload_doc(file: UploadFile = File(...)):
    content = await file.read()
    fname = file.filename.lower()
    if fname.endswith((".png", ".jpg", ".jpeg", ".webp")):
        img_b64 = base64.b64encode(content).decode("utf-8")
        return {"type": "image", "filename": file.filename, "image_base64": img_b64}
    if fname.endswith(".pdf"):
        reader = PdfReader(io.BytesIO(content))
        text = "\n".join(page.extract_text() or "" for page in reader.pages)
    elif fname.endswith(".docx"):
        text = extract_docx_text(content)
    else:
        text = content.decode("utf-8", errors="ignore")
    return {"type": "doc", "filename": file.filename, "text": text[:35000]}

@app.post("/api/transcribe")
async def transcribe_voice(file: UploadFile = File(...)):
    if not groq_client:
        raise HTTPException(status_code=500, detail="GROQ_API_KEY नहीं मिली।")
    audio_bytes = await file.read()
    temp_name = f"temp_{datetime.now().timestamp()}.webm"
    with open(temp_name, "wb") as f:
        f.write(audio_bytes)
    try:
        with open(temp_name, "rb") as f:
            res = groq_client.audio.transcriptions.create(file=f, model=WHISPER_MODEL)
        return {"text": res.text}
    finally:
        if os.path.exists(temp_name):
            os.remove(temp_name)

@app.post("/api/chat")
def chat(req: ChatRequest):
    conn = get_db()
    conv_id = req.conversation_id
    ws = req.workspace or "General"
    is_temp = req.temporary_chat

    history_msgs = []
    if not is_temp:
        if not conv_id:
            cur = conn.cursor()
            cur.execute("INSERT INTO conversations (username, title, workspace, pinned, created_at) VALUES (?, ?, ?, 0, ?)", (req.username, req.prompt[:50], ws, datetime.now().isoformat()))
            conv_id = cur.lastrowid

        past_rows = conn.execute("SELECT role, content FROM messages WHERE username=? AND conversation_id=? ORDER BY id DESC LIMIT 12", (req.username, conv_id)).fetchall()
        history_msgs = [{"role": r["role"], "content": r["content"]} for r in reversed(past_rows)]

        conn.execute("INSERT INTO messages (username, conversation_id, role, content, image_data, created_at) VALUES (?, ?, ?, ?, ?, ?)", (req.username, conv_id, "user", req.prompt, req.uploaded_image_base64, datetime.now().isoformat()))
        conn.commit()
        auto_extract_memory(req.username, req.prompt, ws)

    settings = conn.execute("SELECT * FROM app_settings WHERE username=?", (req.username,)).fetchone()
    language = settings["language"] if settings else "Hindi"
    bot_mode = settings["bot_mode"] if settings else "दोस्ताना"
    voice_speed = settings["voice_speed"] if settings else "सामान्य"
    voice_accent = settings["voice_accent"] if (settings and "voice_accent" in settings.keys()) else "co.in"
    custom_prompt = settings["custom_prompt"] if (settings and "custom_prompt" in settings.keys()) else ""

    reply_text = ""
    image_b64 = None
    used_model_badge = "Jugnu Core"

    if is_creator_question(req.prompt):
        reply_text = creator_answer()
    elif is_image_request(req.prompt) and not req.uploaded_image_base64:
        img_bytes, err = generate_gemini_image(req.prompt, req.aspect_ratio or "1:1")
        if img_bytes:
            image_b64 = base64.b64encode(img_bytes).decode("utf-8")
            reply_text = "✨ मैंने आपके लिए HD तस्वीर तैयार कर दी है।"
            used_model_badge = "🎨 Gemini 3.1 Image"
        else:
            reply_text = f"Image बनाने में समस्या आई: {err}"
    else:
        memories = [] if is_temp else conn.execute("SELECT memory, category FROM user_memories WHERE username=? ORDER BY id DESC LIMIT 25", (req.username,)).fetchall()
        kb_docs = [] if is_temp else conn.execute("SELECT doc_name, doc_text FROM knowledge_base WHERE username=? ORDER BY id DESC LIMIT 5", (req.username,)).fetchall()
        sys_prompt = build_system_prompt(language, bot_mode, memories, kb_docs, custom_prompt, ws, req.is_voice_call)

        extra = ""
        if req.web_search_enabled:
            extra += web_search(req.prompt)
        if req.file_context:
            extra += "\n\nAttached Documents Content:\n" + req.file_context[:35000]

        msgs = [{"role": "system", "content": sys_prompt}] + history_msgs + [{"role": "user", "content": req.prompt + extra}]
        convo_text = sys_prompt + "\n\n" + "\n".join(f"{m['role']}: {m['content']}" for m in history_msgs) + f"\nuser: {req.prompt + extra}"

        if req.uploaded_image_base64 and gemini_client:
            try:
                img_bytes = base64.b64decode(req.uploaded_image_base64)
                resp = gemini_client.models.generate_content(
                    model=GEMINI_TEXT_MODEL,
                    contents=[sys_prompt + "\n" + req.prompt, types.Part.from_bytes(data=img_bytes, mime_type="image/jpeg")]
                )
                reply_text = resp.text
                used_model_badge = "👁️ Gemini Vision"
            except Exception as e:
                reply_text = f"फोटो पढ़ने में समस्या आई: {e}"
        else:
            reply_text, used_model_badge = execute_model_routing(req.ai_provider or "auto", msgs, convo_text)

    if not is_temp and conv_id:
        conn.execute("INSERT INTO messages (username, conversation_id, role, content, image_data, created_at) VALUES (?, ?, ?, ?, ?, ?)", (req.username, conv_id, "assistant", reply_text, image_b64, datetime.now().isoformat()))
        msg_count = conn.execute("SELECT COUNT(*) as c FROM messages WHERE conversation_id=? AND role='user'", (conv_id,)).fetchone()["c"]
        if msg_count == 1:
            conn.execute("UPDATE conversations SET title=? WHERE id=?", (req.prompt[:50], conv_id))
        conn.commit()

    conn.close()

    audio_b64 = make_tts_base64(reply_text, language, voice_speed, voice_accent) if (req.voice_response or req.is_voice_call) else None

    return {
        "conversation_id": conv_id,
        "reply": reply_text,
        "model_used": used_model_badge,
        "image_base64": image_b64,
        "audio_base64": audio_b64
    }