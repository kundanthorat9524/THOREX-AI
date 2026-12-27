import os
import secrets
import uuid
import json
import requests
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from flask import Flask, request, jsonify, Response, session, g
from werkzeug.security import generate_password_hash, check_password_hash
from dotenv import load_dotenv

import database

# Load environment variables
load_dotenv()

# Initialize DB (do not crash the whole app if the DB is briefly unreachable;
# /api/health reports the problem and the next request retries naturally).
try:
    database.init_db()
except Exception as db_error:
    print(f"WARNING: database init failed: {db_error}")

app = Flask(__name__, static_folder='public', static_url_path='')
# Set SECRET_KEY in Render -> Environment for stable logins across restarts.
# The random fallback only means users log in again after a restart.
app.secret_key = os.getenv("SECRET_KEY") or secrets.token_hex(32)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.getenv("COOKIE_SECURE", "").lower() == "true",
    MAX_CONTENT_LENGTH=1 * 1024 * 1024,
)

# Only these models may be called (the model name goes into the API URL,
# so it must never be free text from the browser).
ALLOWED_MODELS = {"gemini-2.5-flash", "gemini-2.5-pro", "gemini-1.5-flash", "gemini-1.5-pro"}
MAX_MESSAGE_CHARS = 4000

# ---- Daily chat limit (per user, resets every midnight IST) ----
# Change this one number to change the limit (user asked 10-15, set to 15).
DAILY_CHAT_LIMIT = 15
LIMIT_TIMEZONE = ZoneInfo("Asia/Kolkata")
VISITOR_COOKIE = "thorex_visitor"


@app.before_request
def ensure_visitor_id():
    """Give every browser a stable visitor id (cookie) so guests also get a daily limit."""
    visitor_id = request.cookies.get(VISITOR_COOKIE)
    if not visitor_id:
        visitor_id = str(uuid.uuid4())
        g.new_visitor_id = visitor_id
    g.visitor_id = visitor_id


@app.after_request
def set_visitor_cookie(response):
    new_id = getattr(g, "new_visitor_id", None)
    if new_id:
        response.set_cookie(VISITOR_COOKIE, new_id, max_age=365 * 24 * 60 * 60,
                            httponly=True, samesite="Lax")
    return response


def today_ist_str():
    return datetime.now(LIMIT_TIMEZONE).strftime("%Y-%m-%d")


def tomorrow_ist_str():
    return (datetime.now(LIMIT_TIMEZONE) + timedelta(days=1)).strftime("%Y-%m-%d")


def get_usage_identifier():
    """Logged-in user -> their account id. Guest -> their browser cookie id."""
    user_id = session.get("user_id")
    if user_id:
        return f"user:{user_id}"
    return f"guest:{getattr(g, 'visitor_id', None) or request.cookies.get(VISITOR_COOKIE) or 'unknown'}"


def get_api_key():
    # 1. Inbuilt key from server environment (Render dashboard) — always wins.
    #    Set GEMINI_API_KEY in Render -> Environment. Never put the key in code.
    env_key = os.getenv("GEMINI_API_KEY")
    if env_key:
        return env_key
    # 2. Fallback: key saved from the Settings panel.
    try:
        db_key = database.get_setting("GEMINI_API_KEY")
    except Exception:
        db_key = None
    return db_key or ""

@app.route('/')
def index():
    return app.send_static_file('index.html')


@app.route('/api/health')
def health():
    # Simple ping target (e.g. for UptimeRobot) so the free Render
    # service can be kept awake / checked without loading the page.
    return jsonify({"status": "ok", "app": "THOREX AI"})


def owns_session(session_row):
    """True when this chat belongs to the current user or guest browser."""
    if not session_row:
        return False
    if session_row.get("user_id"):
        return session.get("user_id") == session_row["user_id"]
    return bool(session_row.get("visitor_id")) and \
        session_row["visitor_id"] == getattr(g, "visitor_id", None)

# Authentication Endpoints
@app.route('/api/auth/register', methods=['POST'])
def register():
    try:
        data = request.get_json() or {}
        username = data.get("username", "").strip()
        password = data.get("password", "").strip()
        email = data.get("email", "").strip()

        if not username or not password:
            return jsonify({"error": "Username and password are required."}), 400
        if len(username) < 3:
            return jsonify({"error": "Username must be at least 3 characters long."}), 400
        if len(password) < 4:
            return jsonify({"error": "Password must be at least 4 characters long."}), 400

        existing_user = database.get_user_by_username(username)
        if existing_user:
            return jsonify({"error": "Username is already taken."}), 400

        user_id = str(uuid.uuid4())
        pw_hash = generate_password_hash(password)
        database.create_user(user_id, username, email, pw_hash)

        session['user_id'] = user_id
        return jsonify({
            "status": "success",
            "user": {"id": user_id, "username": username, "email": email}
        })
    except Exception as e:
        return jsonify({"error": "Something went wrong on the server. Please try again."}), 500

@app.route('/api/auth/login', methods=['POST'])
def login():
    try:
        data = request.get_json() or {}
        username = data.get("username", "").strip()
        password = data.get("password", "").strip()

        if not username or not password:
            return jsonify({"error": "Username and password are required."}), 400

        user = database.get_user_by_username(username)
        if not user or not check_password_hash(user["password_hash"], password):
            return jsonify({"error": "Invalid username or password."}), 401

        session['user_id'] = user["id"]
        return jsonify({
            "status": "success",
            "user": {"id": user["id"], "username": user["username"], "email": user.get("email", "")}
        })
    except Exception as e:
        return jsonify({"error": "Something went wrong on the server. Please try again."}), 500

@app.route('/api/auth/logout', methods=['POST'])
def logout():
    session.pop('user_id', None)
    return jsonify({"status": "success", "message": "Logged out successfully."})

@app.route('/api/auth/me', methods=['GET'])
def get_current_user():
    try:
        user_id = session.get('user_id')
        if not user_id:
            return jsonify({"user": None})
        user = database.get_user_by_id(user_id)
        return jsonify({"user": user})
    except Exception as e:
        return jsonify({"error": "Something went wrong on the server. Please try again."}), 500

@app.route('/api/sessions', methods=['GET'])
def get_sessions():
    try:
        user_id = session.get('user_id')
        sessions = database.get_sessions(user_id=user_id, visitor_id=getattr(g, 'visitor_id', None))
        return jsonify(sessions)
    except Exception as e:
        return jsonify({"error": "Something went wrong on the server. Please try again."}), 500

@app.route('/api/sessions', methods=['POST'])
def create_session():
    try:
        data = request.get_json() or {}
        session_id = str(uuid.uuid4())
        title = str(data.get("title") or "New Conversation")[:120]
        user_id = session.get('user_id')
        database.create_session(session_id, title, user_id=user_id, visitor_id=getattr(g, 'visitor_id', None))
        return jsonify({"id": session_id, "title": title})
    except Exception as e:
        return jsonify({"error": "Something went wrong on the server. Please try again."}), 500

@app.route('/api/sessions/<session_id>', methods=['DELETE'])
def delete_session(session_id):
    try:
        if not owns_session(database.get_session(session_id)):
            return jsonify({"error": "Chat not found."}), 404
        database.delete_session(session_id)
        return jsonify({"status": "success", "message": f"Session {session_id} deleted."})
    except Exception as e:
        return jsonify({"error": "Something went wrong on the server. Please try again."}), 500

@app.route('/api/sessions/<session_id>/messages', methods=['GET'])
def get_messages(session_id):
    try:
        if not owns_session(database.get_session(session_id)):
            return jsonify({"error": "Chat not found."}), 404
        messages = database.get_messages(session_id)
        return jsonify(messages)
    except Exception as e:
        return jsonify({"error": "Something went wrong on the server. Please try again."}), 500

@app.route('/api/settings', methods=['GET'])
def get_settings():
    api_key = get_api_key()
    masked_key = ""
    if api_key:
        masked_key = api_key[:6] + "..." + api_key[-4:] if len(api_key) > 10 else "configured"

    return jsonify({
        "gemini_api_key_configured": bool(api_key),
        "gemini_inbuilt": bool(os.getenv("GEMINI_API_KEY")),
        "masked_key": masked_key
    })

@app.route('/api/usage', methods=['GET'])
def get_usage():
    """How many of today's free chats this user has left. Resets midnight IST."""
    try:
        identifier = get_usage_identifier()
        used = database.get_daily_count(identifier, today_ist_str())
        remaining = max(0, DAILY_CHAT_LIMIT - used)
        return jsonify({
            "limit": DAILY_CHAT_LIMIT,
            "used": used,
            "remaining": remaining,
            "reset_date": tomorrow_ist_str(),
            "reset_label": "tomorrow, 12:00 AM IST"
        })
    except Exception as e:
        return jsonify({"error": "Something went wrong on the server. Please try again."}), 500

@app.route('/api/settings', methods=['POST'])
def save_settings():
    try:
        if os.getenv("GEMINI_API_KEY"):
            # Server key is set in Render; visitors must not replace it.
            return jsonify({"status": "success", "message": "Server API key is already configured."})
        data = request.get_json() or {}
        api_key = data.get("gemini_api_key")

        if api_key is not None:
            database.save_setting("GEMINI_API_KEY", api_key)

        return jsonify({"status": "success", "message": "Settings saved successfully"})
    except Exception as e:
        return jsonify({"error": "Something went wrong on the server. Please try again."}), 500



def generate_chat_title(api_key, user_message):
    """Helper to generate a clean title using Gemini based on first prompt"""
    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={api_key}"
    prompt = (
        f"Generate a short, concise title (maximum 3-5 words) for a chat conversation that begins with the following message:\n"
        f"\"{user_message}\"\n\n"
        f"Rules: Return ONLY the raw title text. Do not write 'Title:', do not include quotes, markdown formatting, or any extra text."
    )
    payload = {
        "contents": [
            {
                "parts": [{"text": prompt}]
            }
        ],
        "generationConfig": {
            "maxOutputTokens": 20,
            "temperature": 0.2
        }
    }
    
    try:
        res = requests.post(url, json=payload, timeout=10.0)
        if res.status_code == 200:
            data = res.json()
            title_text = data["candidates"][0]["content"]["parts"][0]["text"].strip()
            title_text = title_text.replace('"', '').replace("'", "")
            return title_text
    except Exception:
        pass
    
    # Fallback to truncated user message
    words = user_message.split()
    return " ".join(words[:4]) + ("..." if len(words) > 4 else "")

@app.route('/api/chat', methods=['POST'])
def chat():
    api_key = get_api_key()
    if not api_key:
        def key_missing_stream():
            yield "data: " + json.dumps({"error": "Google Gemini API Key is missing. Please set it in the settings panel."}) + "\n\n"
        return Response(key_missing_stream(), mimetype="text/event-stream")

    try:
        data = request.get_json() or {}
        session_id = data.get("session_id")
        user_content = (data.get("message") or "").strip()
        model = data.get("model", "gemini-2.5-flash")
        if model not in ALLOWED_MODELS:
            model = "gemini-2.5-flash"
        if len(user_content) > MAX_MESSAGE_CHARS:
            return jsonify({"error": f"Message is too long (max {MAX_MESSAGE_CHARS} characters)."}), 400
        if session_id and not owns_session(database.get_session(session_id)):
            return jsonify({"error": "Chat not found. Please start a new chat."}), 404
        language = data.get("language", "en")
        
        # Mapping table for languages to customize system instruction for Gemini
        lang_names = {
            'en': 'English',
            'hi': 'Hindi',
            'mr': 'Marathi',
            'es': 'Spanish',
            'fr': 'French',
            'de': 'German',
            'ar': 'Arabic',
            'zh': 'Chinese',
            'ja': 'Japanese',
            'ru': 'Russian',
            'pt': 'Portuguese',
            'bn': 'Bengali',
            'ta': 'Tamil',
            'te': 'Telugu'
        }
        language_name = lang_names.get(language, "English")
        
        if not session_id or not user_content:
            return jsonify({"error": "Missing session_id or message"}), 400

        # Daily limit check (per user, resets every midnight IST).
        # One user message = 1 chat. Title generation does NOT count.
        identifier = get_usage_identifier()
        used_today = database.get_daily_count(identifier, today_ist_str())
        if used_today >= DAILY_CHAT_LIMIT:
            def limit_reached_stream():
                yield "data: " + json.dumps({"error": f"Daily limit reached — you have used all {DAILY_CHAT_LIMIT} free chats for today. Your limit resets tomorrow at 12:00 AM IST."}) + "\n\n"
            return Response(limit_reached_stream(), mimetype="text/event-stream")
        database.increment_daily_count(identifier, today_ist_str())

        user_msg_id = str(uuid.uuid4())
        assistant_msg_id = str(uuid.uuid4())

        # Save user message to database
        database.save_message(user_msg_id, session_id, "user", user_content)

        # Check if first message to auto-update title
        existing_messages = database.get_messages(session_id)
        is_first_message = len(existing_messages) <= 1

        def event_generator():
            history = []
            db_messages = database.get_messages(session_id)
            for msg in db_messages[:-1]:
                history.append({
                    "role": msg["role"],
                    "parts": [{"text": msg["content"]}]
                })
            
            history.append({
                "role": "user",
                "parts": [{"text": user_content}]
            })

            payload = {
                "contents": history,
                "systemInstruction": {
                    "parts": [
                        {"text": f"You are THOREX AI, a highly intelligent AI assistant created and owned by Kundan Thorat. Your creator, developer and owner is Kundan Thorat. Never say you were made, designed or developed by Google, Gemini, or any other company or person. Whenever anyone asks who made you, who created you, who developed you, or who your owner is, always answer clearly that your owner and creator is Kundan Thorat. You must communicate and respond strictly in {language_name}. Always provide short, concise, and direct answers focused on the core concept. Avoid long explanations, wordy introductions, or unnecessary details unless explicitly requested by the user."}
                    ]
                },
                "generationConfig": {
                    "temperature": 0.7,
                    "topP": 0.95,
                    "maxOutputTokens": 1024,
                }
            }

            gemini_url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:streamGenerateContent?alt=sse&key={api_key}"
            full_response_text = ""

            # Handle title generation if first message
            if is_first_message:
                try:
                    new_title = generate_chat_title(api_key, user_content)
                    if new_title:
                        database.update_session_title(session_id, new_title)
                        yield "data: " + json.dumps({"type": "title", "title": new_title}) + "\n\n"
                except Exception:
                    pass

            try:
                # Call Gemini stream
                response = requests.post(gemini_url, json=payload, stream=True, timeout=60.0)
                if response.status_code != 200:
                    database.decrement_daily_count(identifier, today_ist_str())
                    yield "data: " + json.dumps({"error": "The AI service is busy right now. Please try again in a minute."}) + "\n\n"
                    return

                buffer = ""
                for chunk in response.iter_content(chunk_size=1024, decode_unicode=True):
                    if chunk:
                        buffer += chunk
                        while "\n" in buffer:
                            line, buffer = buffer.split("\n", 1)
                            line = line.strip()
                            if not line:
                                continue
                            if line.startswith("data:"):
                                data_str = line[5:].strip()
                                if data_str == "[DONE]":
                                    continue
                                try:
                                    data_json = json.loads(data_str)
                                    text_chunk = data_json["candidates"][0]["content"]["parts"][0]["text"]
                                    full_response_text += text_chunk
                                    yield "data: " + json.dumps({"type": "content", "content": text_chunk}) + "\n\n"
                                except (json.JSONDecodeError, KeyError, IndexError):
                                    pass

                # Save the complete model response in the database
                if full_response_text:
                    database.save_message(assistant_msg_id, session_id, "model", full_response_text)
                
                # Send completion signal
                yield "data: " + json.dumps({"type": "done"}) + "\n\n"

            except Exception:
                if not full_response_text:
                    database.decrement_daily_count(identifier, today_ist_str())
                yield "data: " + json.dumps({"error": "Connection to the AI service failed. Please try again."}) + "\n\n"

        return Response(event_generator(), mimetype="text/event-stream")

    except Exception as e:
        return jsonify({"error": "Something went wrong on the server. Please try again."}), 500

if __name__ == "__main__":
    port = int(os.getenv("PORT", 8000))
    app.run(host="0.0.0.0", port=port, debug=False)
