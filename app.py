import os
import io
import json
import time
import uuid
import base64
import random
import hashlib
import secrets
import sqlite3
import zipfile
import threading
import re
from urllib.parse import urlparse, quote
import requests
from flask import (
    Flask, request, jsonify, send_from_directory,
    render_template_string, redirect, session
)
from flask_socketio import SocketIO, emit
import qrcode
from werkzeug.utils import secure_filename

app = Flask(__name__)
app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY', 'neon-ultimate-vault-pro-v10-pinshield')
app.config['MAX_CONTENT_LENGTH'] = 1000 * 1024 * 1024  # 1GB Max
socketio = SocketIO(app, cors_allowed_origins="*", async_mode='threading')

# --- CLOUD CONFIG (SUPABASE FOR FOREVER STORAGE) ---
SUPABASE_URL = os.environ.get('SUPABASE_URL', '').strip().rstrip('/')
SUPABASE_KEY = os.environ.get('SUPABASE_SERVICE_KEY', '').strip()
SUPABASE_BUCKET = os.environ.get('SUPABASE_BUCKET', 'vault-files').strip()
USE_SUPABASE = bool(SUPABASE_URL and SUPABASE_KEY)

# --- LOCAL FOLDERS & SQLITE FALLBACK ---
BASE_DIR = os.path.abspath(os.path.dirname(__file__))
UPLOAD_FOLDER = os.path.join(BASE_DIR, 'vault_uploads')
TEMP_FOLDER = os.path.join(BASE_DIR, 'vault_temp')
PERMANENT_FOLDER = os.path.join(BASE_DIR, 'vault_permanent')
SQLITE_DB = os.path.join(PERMANENT_FOLDER, 'vaults.db')

os.makedirs(UPLOAD_FOLDER, exist_ok=True)
os.makedirs(TEMP_FOLDER, exist_ok=True)
os.makedirs(PERMANENT_FOLDER, exist_ok=True)

DB_LOCK = threading.Lock()

def init_sqlite():
    with DB_LOCK:
        conn = sqlite3.connect(SQLITE_DB)
        conn.execute('''
            CREATE TABLE IF NOT EXISTS vaults (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                caption TEXT DEFAULT '',
                content_type TEXT DEFAULT 'file',
                links TEXT DEFAULT '[]',
                files TEXT DEFAULT '[]',
                password_hash TEXT DEFAULT '',
                direct_redirect INTEGER DEFAULT 0,
                unwrap_anim INTEGER DEFAULT 0,
                created_at INTEGER NOT NULL
            )
        ''')
        conn.commit()
        conn.close()

init_sqlite()

def sb_headers(extra=None):
    h = {
        'apikey': SUPABASE_KEY,
        'Authorization': f'Bearer {SUPABASE_KEY}',
    }
    if extra:
        h.update(extra)
    return h

def get_base_url():
    """Ensures proper https:// URL behind Render / reverse proxies."""
    proto = request.headers.get('X-Forwarded-Proto', request.scheme).split(',')[0].strip()
    host = request.headers.get('X-Forwarded-Host', request.host).split(',')[0].strip()
    return f"{proto}://{host}".rstrip('/')

def get_client_ip():
    return request.headers.get('X-Forwarded-For', request.remote_addr or 'unknown').split(',')[0].strip()

# ================= STORAGE ABSTRACTION (WRITE + DIRECT ID READ ONLY — NO LISTING) =================
def db_save_vault(vault):
    if USE_SUPABASE:
        r = requests.post(
            f"{SUPABASE_URL}/rest/v1/vaults",
            headers=sb_headers({'Content-Type': 'application/json', 'Prefer': 'return=minimal'}),
            json=vault,
            timeout=20
        )
        r.raise_for_status()
        return

    with DB_LOCK:
        conn = sqlite3.connect(SQLITE_DB)
        conn.execute('''
            INSERT OR REPLACE INTO vaults
            (id, title, caption, content_type, links, files, password_hash, direct_redirect, unwrap_anim, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (
            vault['id'], vault['title'], vault['caption'], vault['content_type'],
            json.dumps(vault['links']), json.dumps(vault['files']),
            vault['password_hash'], int(vault['direct_redirect']),
            int(vault['unwrap_anim']), int(vault['created_at'])
        ))
        conn.commit()
        conn.close()

def db_get_vault(vault_id):
    if USE_SUPABASE:
        r = requests.get(
            f"{SUPABASE_URL}/rest/v1/vaults",
            headers=sb_headers(),
            params={'id': f'eq.{vault_id}', 'select': '*'},
            timeout=15
        )
        r.raise_for_status()
        rows = r.json()
        return rows[0] if rows else None

    with DB_LOCK:
        conn = sqlite3.connect(SQLITE_DB)
        conn.row_factory = sqlite3.Row
        row = conn.execute('SELECT * FROM vaults WHERE id = ?', (vault_id,)).fetchone()
        conn.close()
        if not row:
            return None
        d = dict(row)
        d['links'] = json.loads(d['links'] or '[]')
        d['files'] = json.loads(d['files'] or '[]')
        d['direct_redirect'] = bool(d['direct_redirect'])
        d['unwrap_anim'] = bool(d['unwrap_anim'])
        return d

def storage_save_perm_file(vault_id, safe_name, file_storage):
    if USE_SUPABASE:
        data = file_storage.read()
        obj_path = f"{vault_id}/{quote(safe_name)}"
        content_type = file_storage.mimetype or 'application/octet-stream'
        r = requests.post(
            f"{SUPABASE_URL}/storage/v1/object/{SUPABASE_BUCKET}/{obj_path}",
            headers=sb_headers({'Content-Type': content_type, 'x-upsert': 'true'}),
            data=data,
            timeout=60
        )
        r.raise_for_status()
        return

    vault_dir = os.path.join(PERMANENT_FOLDER, vault_id)
    os.makedirs(vault_dir, exist_ok=True)
    file_storage.save(os.path.join(vault_dir, safe_name))

def storage_signed_url(vault_id, filename, as_download=False):
    obj_path = f"{vault_id}/{quote(filename)}"
    r = requests.post(
        f"{SUPABASE_URL}/storage/v1/object/sign/{SUPABASE_BUCKET}/{obj_path}",
        headers=sb_headers({'Content-Type': 'application/json'}),
        json={'expiresIn': 300},
        timeout=15
    )
    r.raise_for_status()
    signed = r.json().get('signedURL', '')
    full_url = f"{SUPABASE_URL}/storage/v1{signed}"
    if as_download:
        sep = '&' if '?' in full_url else '?'
        full_url += f"{sep}download={quote(filename)}"
    return full_url

# --- PASSWORD HELPERS ---
def hash_password(pw):
    if not pw:
        return ''
    salt = secrets.token_hex(8)
    digest = hashlib.sha256((salt + pw).encode('utf-8')).hexdigest()
    return f"{salt}${digest}"

def verify_password(pw, stored_hash):
    if not stored_hash or '$' not in stored_hash:
        return False
    salt, expected = stored_hash.split('$', 1)
    actual = hashlib.sha256((salt + pw).encode('utf-8')).hexdigest()
    return secrets.compare_digest(actual, expected)

# --- SESSION, PIN & BRUTE-FORCE PROTECTION ---
SESSION_TOKEN = str(uuid.uuid4().hex)[:10]

# RECEIVE VARIABLES (Phone -> Laptop)
RECEIVE_PIN = ""
FILES_FOR_LAPTOP = {}

# ONE-TIME SEND VARIABLES (Laptop -> Phone)
SEND_PIN = ""
FILES_FOR_PHONE = {}
TEMP_SHARE_LINKS = []
TEMP_SHARE_TIMESTAMP = 0

CONNECTED_DEVICES = {}
PIN_FAIL_TRACKER = {}  # { (ip, action): {'count': int, 'blocked_until': float} }

# ================= BACKGROUND THREAD (SELF-DESTRUCT FOR TEMP ONLY) =================
def auto_destruct_worker():
    global TEMP_SHARE_LINKS, TEMP_SHARE_TIMESTAMP
    while True:
        time.sleep(5)
        current_time = time.time()

        laptop_changed = False
        for filepath, timestamp in list(FILES_FOR_LAPTOP.items()):
            if current_time - timestamp > 60:
                if os.path.exists(filepath):
                    try:
                        os.remove(filepath)
                    except Exception:
                        pass
                FILES_FOR_LAPTOP.pop(filepath, None)
                laptop_changed = True
        if laptop_changed:
            socketio.emit('refresh_uploads')

        phone_changed = False
        for filepath, timestamp in list(FILES_FOR_PHONE.items()):
            if current_time - timestamp > 60:
                if os.path.exists(filepath):
                    try:
                        os.remove(filepath)
                    except Exception:
                        pass
                FILES_FOR_PHONE.pop(filepath, None)
                phone_changed = True

        if TEMP_SHARE_TIMESTAMP > 0 and (current_time - TEMP_SHARE_TIMESTAMP > 60):
            TEMP_SHARE_LINKS = []
            TEMP_SHARE_TIMESTAMP = 0
            phone_changed = True

        if phone_changed:
            socketio.emit('refresh_downloads')

threading.Thread(target=auto_destruct_worker, daemon=True).start()

def get_safe_filename(filename):
    safe = secure_filename(filename)
    if not safe:
        safe = f"file_{int(time.time())}.dat"
    return safe

def parse_links(raw_links):
    cleaned = []
    if not raw_links:
        return cleaned
    for line in raw_links.splitlines():
        item = line.strip()
        if not item:
            continue
        if not re.match(r'^https?://', item, re.IGNORECASE):
            item = 'https://' + item
        cleaned.append(item)
    return cleaned

def auto_vault_label(files, links):
    if files:
        return files[0] if len(files) == 1 else f"{files[0]} (+{len(files)-1})"
    if links:
        domain = urlparse(links[0]).netloc or links[0]
        return domain if len(links) == 1 else f"{domain} (+{len(links)-1})"
    return "Permanent Drop"

@app.after_request
def add_header(response):
    response.headers['Access-Control-Allow-Origin'] = '*'
    return response

def generate_qr_base64(url, action='share'):
    """High-contrast dark-on-white QR with full quiet zone for instant camera scan."""
    ec = qrcode.constants.ERROR_CORRECT_M if action == 'receive' else qrcode.constants.ERROR_CORRECT_H
    qr = qrcode.QRCode(
        version=None,
        error_correction=ec,
        box_size=12,
        border=4
    )
    qr.add_data(url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="#0b0b18", back_color="#ffffff")
    buf = io.BytesIO()
    img.save(buf, format='PNG')
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()

# ================= ROUTES =================
@app.route('/health')
def health_check():
    """Keep-Alive endpoint: pings DB so Supabase free tier never pauses."""
    try:
        if USE_SUPABASE:
            requests.get(
                f"{SUPABASE_URL}/rest/v1/vaults",
                headers=sb_headers(),
                params={'select': 'id', 'limit': '1'},
                timeout=10
            )
        else:
            with DB_LOCK:
                conn = sqlite3.connect(SQLITE_DB)
                conn.execute('SELECT 1')
                conn.close()
        return jsonify({'status': 'alive', 'storage': 'supabase' if USE_SUPABASE else 'sqlite'})
    except Exception as e:
        return jsonify({'status': 'error', 'msg': str(e)}), 500

@app.route('/')
def index():
    return render_template_string(
        HTML_TEMPLATE,
        mode='laptop',
        storage_mode='supabase' if USE_SUPABASE else 'sqlite'
    )

@app.route('/auth')
def phone_view():
    token = request.args.get('token')
    action = request.args.get('action')
    if token == SESSION_TOKEN:
        return render_template_string(HTML_TEMPLATE, mode='phone_auth', phone_action=action)
    return "<h1>403 FORBIDDEN - INVALID SECURITY TOKEN (PLEASE SCAN LATEST QR)</h1>", 403

@app.route('/v/<vault_id>', methods=['GET', 'POST'])
def permanent_vault_view(vault_id):
    if not re.match(r'^[a-zA-Z0-9_-]+$', vault_id):
        return "<h1>404 - INVALID VAULT ID</h1>", 404
    vault = db_get_vault(vault_id)
    if not vault:
        return render_template_string(HTML_TEMPLATE, mode='vault_not_found'), 404

    if vault.get('password_hash'):
        unlocked_key = f"unlocked_{vault_id}"
        error_msg = ''
        if request.method == 'POST':
            entered = request.form.get('password', '')
            if verify_password(entered, vault['password_hash']):
                session[unlocked_key] = True
                return redirect(f"/v/{vault_id}")
            else:
                error_msg = 'Wrong Password! Try again.'
        if not session.get(unlocked_key):
            return render_template_string(
                HTML_TEMPLATE,
                mode='vault_locked',
                vault=vault,
                error_msg=error_msg
            )

    links = vault.get('links') or []
    files = vault.get('files') or []
    if vault.get('direct_redirect') and len(links) == 1 and not files and not vault.get('unwrap_anim'):
        return redirect(links[0])

    if not USE_SUPABASE:
        vault_dir = os.path.join(PERMANENT_FOLDER, vault_id)
        files = [f for f in files if os.path.exists(os.path.join(vault_dir, f))]

    vault_copy = dict(vault)
    vault_copy['files'] = files
    redirect_after_unwrap = links[0] if (vault.get('direct_redirect') and len(links) == 1 and not files) else ''

    return render_template_string(
        HTML_TEMPLATE,
        mode='permanent_view',
        vault=vault_copy,
        redirect_after_unwrap=redirect_after_unwrap
    )

@app.route('/api/verify_pin', methods=['POST'])
def verify_pin():
    data = request.json or {}
    action = data.get('action')
    pin = str(data.get('pin', '')).strip()
    now = time.time()
    key = (get_client_ip(), action)

    rec = PIN_FAIL_TRACKER.get(key, {'count': 0, 'blocked_until': 0})
    if now < rec['blocked_until']:
        wait_sec = int(rec['blocked_until'] - now) + 1
        return jsonify({'status': 'locked', 'msg': f'Too many wrong attempts! Wait {wait_sec}s.'}), 429

    valid = (action == 'receive' and pin and secrets.compare_digest(pin, RECEIVE_PIN)) or \
            (action == 'share' and pin and secrets.compare_digest(pin, SEND_PIN))

    if valid:
        PIN_FAIL_TRACKER.pop(key, None)
        return jsonify({'status': 'success'})

    rec['count'] += 1
    if rec['count'] >= 5:
        rec['blocked_until'] = now + 30
        rec['count'] = 0
        PIN_FAIL_TRACKER[key] = rec
        # Notify laptop (no PIN leaked!) that someone failed 5 times
        socketio.emit('pin_security_alert', {'action': action})
        return jsonify({'status': 'locked', 'msg': 'Blocked for 30s due to 5 wrong PIN attempts.'}), 429

    PIN_FAIL_TRACKER[key] = rec
    left = 5 - rec['count']
    return jsonify({'status': 'error', 'msg': f'Incorrect PIN! ({left} attempts left)'})

@app.route('/api/refresh_pin/<action>', methods=['POST'])
def refresh_pin(action):
    """Instantly rotates PIN without deleting current files (if someone peeked)."""
    global RECEIVE_PIN, SEND_PIN
    new_pin = str(random.randint(1000, 9999))
    if action == 'receive':
        RECEIVE_PIN = new_pin
    elif action == 'share':
        SEND_PIN = new_pin
    else:
        return jsonify({'status': 'error'}), 400
    return jsonify({'status': 'success', 'pin': new_pin})

@app.route('/api/qr/<action>')
def get_qr(action):
    global RECEIVE_PIN, SEND_PIN, TEMP_SHARE_LINKS, TEMP_SHARE_TIMESTAMP
    reset = request.args.get('reset')

    if reset == '1':
        if action == 'receive':
            RECEIVE_PIN = str(random.randint(1000, 9999))
            FILES_FOR_LAPTOP.clear()
            socketio.emit('clear_files')
        elif action == 'share':
            SEND_PIN = str(random.randint(1000, 9999))
            FILES_FOR_PHONE.clear()
            TEMP_SHARE_LINKS = []
            TEMP_SHARE_TIMESTAMP = 0

    current_pin = RECEIVE_PIN if action == 'receive' else SEND_PIN
    base_url = get_base_url()
    url = f"{base_url}/auth?token={SESSION_TOKEN}&action={action}"

    return jsonify({'url': url, 'qr': generate_qr_base64(url, action), 'pin': current_pin})

@app.route('/get_file/<path:filename>')
def get_file(filename):
    return send_from_directory(UPLOAD_FOLDER, filename)

@app.route('/get_perm_file/<vault_id>/<path:filename>')
def get_perm_file(vault_id, filename):
    if not re.match(r'^[a-zA-Z0-9_-]+$', vault_id):
        return "Invalid Vault", 400
    vault = db_get_vault(vault_id)
    if not vault:
        return "Vault not found", 404
    if vault.get('password_hash') and not session.get(f"unlocked_{vault_id}"):
        return redirect(f"/v/{vault_id}")

    as_download = request.args.get('dl') == '1'
    if USE_SUPABASE:
        try:
            signed_url = storage_signed_url(vault_id, filename, as_download=as_download)
            return redirect(signed_url)
        except Exception as e:
            return f"Cloud file error: {e}", 500

    vault_dir = os.path.join(PERMANENT_FOLDER, vault_id)
    return send_from_directory(vault_dir, filename, as_attachment=as_download)

@app.route('/api/upload', methods=['POST'])
def handle_upload():
    try:
        files = request.files.getlist('files')
        if not files or files[0].filename == '':
            return jsonify({'error': 'No files', 'msg': 'No files provided'}), 400

        if len(files) > 1:
            zip_filename = f"Vault_Archive_{int(time.time())}.zip"
            zip_path = os.path.join(UPLOAD_FOLDER, zip_filename)
            with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zipf:
                for file in files:
                    if file.filename:
                        safe_name = get_safe_filename(file.filename)
                        temp_path = os.path.join(TEMP_FOLDER, safe_name)
                        file.save(temp_path)
                        zipf.write(temp_path, arcname=safe_name)
                        os.remove(temp_path)
            FILES_FOR_LAPTOP[zip_path] = time.time()
        else:
            file = files[0]
            if file.filename:
                safe_filename = get_safe_filename(file.filename)
                final_path = os.path.join(UPLOAD_FOLDER, safe_filename)
                file.save(final_path)
                FILES_FOR_LAPTOP[final_path] = time.time()

        return jsonify({'status': 'success'})
    except Exception as e:
        return jsonify({'status': 'error', 'msg': str(e)}), 500

@app.route('/api/share_to_phone', methods=['POST'])
def share_to_phone():
    try:
        global SEND_PIN, TEMP_SHARE_LINKS, TEMP_SHARE_TIMESTAMP

        share_mode = request.form.get('mode', 'temp').strip().lower()
        content_type = request.form.get('content_type', 'file').strip().lower()
        caption = request.form.get('caption', '').strip()
        password = request.form.get('password', '').strip()
        direct_redirect = request.form.get('direct_redirect', '0') == '1'
        unwrap_anim = request.form.get('unwrap_anim', '0') == '1'

        files = [f for f in request.files.getlist('files') if f and f.filename] if content_type == 'file' else []
        links = parse_links(request.form.get('links', '')) if content_type == 'link' else []

        if content_type == 'file' and not files:
            return jsonify({'status': 'error', 'msg': 'Please select or drop at least one file!'}), 400
        if content_type == 'link' and not links:
            return jsonify({'status': 'error', 'msg': 'Please paste at least one valid link!'}), 400

        base_url = get_base_url()

        if share_mode == 'permanent':
            vault_id = secrets.token_urlsafe(12)
            saved_files = []
            used_names = set()

            for idx, file in enumerate(files):
                safe_name = get_safe_filename(file.filename)
                if safe_name in used_names:
                    name, ext = os.path.splitext(safe_name)
                    safe_name = f"{name}_{idx}{ext}"
                used_names.add(safe_name)
                storage_save_perm_file(vault_id, safe_name, file)
                saved_files.append(safe_name)

            display_title = caption if caption else auto_vault_label(saved_files, links)
            vault_doc = {
                'id': vault_id,
                'title': display_title,
                'caption': caption,
                'content_type': content_type,
                'links': links,
                'files': saved_files,
                'password_hash': hash_password(password),
                'direct_redirect': bool(direct_redirect and content_type == 'link' and len(links) == 1),
                'unwrap_anim': bool(unwrap_anim),
                'created_at': int(time.time())
            }
            db_save_vault(vault_doc)

            url = f"{base_url}/v/{vault_id}"
            qr_b64 = generate_qr_base64(url, 'permanent')

            return jsonify({
                'status': 'success',
                'mode': 'permanent',
                'caption': caption,
                'url': url,
                'pin': None,
                'locked': bool(password),
                'direct': vault_doc['direct_redirect'],
                'unwrap': vault_doc['unwrap_anim'],
                'qr': qr_b64
            })

        for filepath in list(FILES_FOR_PHONE.keys()):
            if os.path.exists(filepath):
                try:
                    os.remove(filepath)
                except Exception:
                    pass
        FILES_FOR_PHONE.clear()

        now = time.time()
        for idx, file in enumerate(files):
            safe_filename = get_safe_filename(file.filename)
            save_path = os.path.join(UPLOAD_FOLDER, safe_filename)
            if os.path.exists(save_path):
                name, ext = os.path.splitext(safe_filename)
                safe_filename = f"{name}_{int(now)}_{idx}{ext}"
                save_path = os.path.join(UPLOAD_FOLDER, safe_filename)
            file.save(save_path)
            FILES_FOR_PHONE[save_path] = now

        TEMP_SHARE_LINKS = links
        TEMP_SHARE_TIMESTAMP = now if links else 0

        SEND_PIN = str(random.randint(1000, 9999))
        url = f"{base_url}/auth?token={SESSION_TOKEN}&action=share"
        qr_b64 = generate_qr_base64(url, 'share')

        return jsonify({
            'status': 'success',
            'mode': 'temp',
            'caption': caption,
            'url': url,
            'pin': SEND_PIN,
            'qr': qr_b64
        })

    except Exception as e:
        return jsonify({'status': 'error', 'msg': str(e)}), 500

@app.route('/api/list_received')
def list_received():
    files = [os.path.basename(f) for f in FILES_FOR_LAPTOP.keys() if os.path.exists(f)]
    return jsonify({'files': files})

@app.route('/api/list_shared')
def list_shared():
    files = [os.path.basename(f) for f in FILES_FOR_PHONE.keys() if os.path.exists(f)]
    return jsonify({'files': files, 'links': TEMP_SHARE_LINKS})

# ================= SOCKET EVENTS =================
@socketio.on('connect')
def handle_connect():
    ua = request.headers.get('User-Agent', '')
    is_mobile = bool(re.search(r'Mobile|Android|iPhone|iPad', ua))
    CONNECTED_DEVICES[request.sid] = "📱 Mobile Device" if is_mobile else "💻 Command Node"
    emit('update_radar', {'devices': list(CONNECTED_DEVICES.values())}, broadcast=True)

@socketio.on('disconnect')
def handle_disconnect():
    CONNECTED_DEVICES.pop(request.sid, None)
    emit('update_radar', {'devices': list(CONNECTED_DEVICES.values())}, broadcast=True)

@socketio.on('notify_upload')
def handle_notify_upload():
    emit('refresh_uploads', broadcast=True)
    emit('refresh_downloads', broadcast=True)


# ================= HTML / JS TEMPLATE =================
HTML_TEMPLATE = r"""
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>🌈 NEON CLOUD VAULT PRO 🌈</title>
    <script src="https://cdnjs.cloudflare.com/ajax/libs/socket.io/4.5.4/socket.io.js"></script>
    <style>
        :root {
            --bg: #04040b;
            --cyan: #00f3ff;
            --pink: #ff007f;
            --green: #00ff66;
            --orange: #ff6600;
            --purple: #9d00ff;
            --gold: #ffd700;
            --text: #ffffff;
        }
        * { box-sizing: border-box; margin: 0; padding: 0; font-family: 'Segoe UI', system-ui, sans-serif; }

        body {
            background-color: var(--bg);
            color: var(--text);
            padding: 14px;
            display: flex;
            justify-content: center;
            align-items: center;
            min-height: 100vh;
            overflow-x: hidden;
            background: radial-gradient(circle at 50% 45%, #0c0a24 0%, #050510 55%, #020206 100%);
        }

        #neuron-bg {
            position: fixed;
            inset: 0;
            width: 100%;
            height: 100%;
            z-index: 0;
            pointer-events: none;
        }

        .app-layer {
            position: relative;
            z-index: 2;
            width: 100%;
            display: flex;
            justify-content: center;
            align-items: center;
            flex-direction: column;
        }

        .box {
            background: linear-gradient(145deg, rgba(12,14,28,0.88), rgba(5,6,16,0.92));
            backdrop-filter: blur(10px);
            padding: 18px;
            border-radius: 15px;
            border: 1px solid rgba(255,255,255,0.09);
            box-shadow: 0 10px 35px rgba(0,0,0,0.72);
            position: relative;
        }
        .box-cyan { border-top: 3px solid var(--cyan); box-shadow: 0 -4px 22px rgba(0,243,255,0.2); }
        .box-pink { border-top: 3px solid var(--pink); box-shadow: 0 -4px 22px rgba(255,0,127,0.2); }
        .box-orange { border-top: 3px solid var(--orange); box-shadow: 0 -4px 22px rgba(255,102,0,0.2); }
        .box-purple { border-top: 3px solid var(--purple); box-shadow: 0 -4px 22px rgba(157,0,255,0.2); overflow: hidden; }
        .box-green { border-top: 3px solid var(--green); box-shadow: 0 -4px 22px rgba(0,255,102,0.2); }

        .radar-scan-line {
            position: absolute; top: 0; left: 0; width: 100%; height: 3px;
            background: var(--purple);
            box-shadow: 0 0 15px var(--purple), 0 0 30px var(--purple);
            animation: scanRadar 3s linear infinite; z-index: 0; opacity: 0.7;
        }
        @keyframes scanRadar { 0% { top: -10%; opacity: 0; } 10% { opacity: 1; } 90% { opacity: 1; } 100% { top: 110%; opacity: 0; } }

        .grid-container { display: grid; grid-template-columns: 1fr 1fr; gap: 18px; max-width: 960px; width: 100%; position: relative; z-index: 2; align-items: start; }
        h2 { margin-bottom: 12px; font-size: 1rem; text-transform: uppercase; letter-spacing: 1px; text-shadow: 0 0 10px currentColor; position: relative; z-index: 2; }

        /* PIN PRIVACY BAR (EYE TOGGLE + SILENT COPY + INSTANT REGENERATE) */
        .pin-privacy-bar {
            display: inline-flex;
            align-items: center;
            justify-content: center;
            gap: 12px;
            background: rgba(0, 0, 0, 0.55);
            border: 1.5px solid rgba(255, 255, 255, 0.14);
            border-radius: 14px;
            padding: 8px 14px;
            margin: 6px auto 4px;
        }
        .pin-display {
            font-size: 2.15rem;
            letter-spacing: 10px;
            padding-left: 10px;
            text-align: center;
            font-weight: 900;
            color: var(--text);
            text-shadow: 0 0 16px currentColor;
            user-select: none;
            min-width: 145px;
        }
        .pin-controls {
            display: flex;
            gap: 6px;
            align-items: center;
        }
        .pin-icon-btn {
            width: 36px;
            height: 36px;
            border-radius: 10px;
            border: 1px solid rgba(255,255,255,0.18);
            background: rgba(255,255,255,0.07);
            color: #fff;
            font-size: 1.05rem;
            cursor: pointer;
            display: inline-flex;
            align-items: center;
            justify-content: center;
            transition: 0.2s;
        }
        .pin-icon-btn:hover {
            background: rgba(0, 243, 255, 0.2);
            border-color: var(--cyan);
            transform: scale(1.08);
        }
        .pin-icon-btn.active-eye {
            background: rgba(0, 255, 102, 0.22);
            border-color: var(--green);
            box-shadow: 0 0 12px rgba(0, 255, 102, 0.35);
        }
        .pin-hint {
            font-size: 0.74rem;
            color: #9ca3af;
            margin-bottom: 10px;
            min-height: 16px;
        }
        .pin-hint.alert-warn {
            color: #ff4d6d;
            font-weight: 800;
        }

        .btn {
            background: linear-gradient(45deg, var(--purple), var(--pink));
            color: var(--text); padding: 12px; border: none; border-radius: 10px;
            cursor: pointer; transition: 0.25s; width: 100%; text-transform: uppercase;
            font-weight: 800; font-size: 0.92rem; letter-spacing: 0.5px;
        }
        .btn:hover { filter: brightness(1.16); transform: scale(1.01); }

        .btn-action {
            color: #000; border: none; padding: 7px 12px; border-radius: 7px;
            font-weight: bold; cursor: pointer; text-decoration: none;
            font-size: 0.78rem; text-align: center; display: inline-block; transition: 0.2s;
        }
        .btn-view { background: var(--cyan); box-shadow: 0 0 10px rgba(0,243,255,0.4); }
        .btn-down { background: var(--green); box-shadow: 0 0 10px rgba(0,255,102,0.4); }
        .btn-action:hover { background: #fff; color: #000; box-shadow: 0 0 12px #fff; transform: scale(1.04); }

        .home-wrap { display: flex; flex-direction: column; align-items: center; gap: 36px; text-align: center; }
        .hero-brand {
            font-size: 1.9rem; font-weight: 900; letter-spacing: 4px; text-transform: uppercase;
            background: linear-gradient(90deg, var(--cyan), #b388ff, var(--pink));
            -webkit-background-clip: text; -webkit-text-fill-color: transparent;
            filter: drop-shadow(0 0 16px rgba(0, 243, 255, 0.35));
        }
        .home-container { display: flex; gap: 50px; justify-content: center; align-items: center; flex-wrap: wrap; }
        .big-circle {
            width: 245px; height: 245px; border-radius: 50%;
            display: flex; flex-direction: column; justify-content: center; align-items: center;
            cursor: pointer; transition: 0.35s;
            background: rgba(8, 11, 24, 0.72);
            border: 3px solid rgba(255,255,255,0.14);
            box-shadow: 0 0 35px rgba(0,0,0,0.65), inset 0 0 25px rgba(0,243,255,0.06);
            backdrop-filter: blur(8px);
        }
        .big-circle h1 { font-size: 4.5rem; margin-bottom: 8px; text-shadow: 0 0 20px currentColor; }
        .big-circle h2 { font-size: 1.65rem; font-weight: 900; text-shadow: 0 0 10px currentColor; color: #fff; margin-bottom: 0; }
        .circle-receive:hover { border-color: var(--cyan); box-shadow: 0 0 50px var(--cyan), inset 0 0 25px rgba(0,243,255,0.2); transform: scale(1.06); }
        .circle-receive:hover h2 { color: var(--cyan); }
        .circle-send:hover { border-color: var(--orange); box-shadow: 0 0 50px var(--orange), inset 0 0 25px rgba(255,102,0,0.2); transform: scale(1.06); }
        .circle-send:hover h2 { color: var(--orange); }

        .qr-white-frame {
            display: inline-block;
            background: #ffffff;
            padding: 12px;
            border-radius: 16px;
            border: 3px solid var(--cyan);
            box-shadow: 0 0 28px rgba(0, 243, 255, 0.45);
        }
        .qr-white-frame img { display: block; width: 215px; height: 215px; border-radius: 6px; }

        .switch-row {
            display: grid; grid-template-columns: 1fr 1fr; gap: 8px;
            background: rgba(0,0,0,0.55); padding: 5px; border-radius: 10px;
            border: 1px solid rgba(255,255,255,0.08); margin-bottom: 11px;
        }
        .mode-btn, .tab-btn {
            padding: 9px 8px; border: 1.5px solid transparent; border-radius: 8px;
            background: transparent; color: #999; font-weight: 800; cursor: pointer;
            transition: 0.2s; font-size: 0.8rem;
        }
        .mode-btn.active-temp { background: rgba(255,102,0,0.16); border-color: var(--orange); color: var(--orange); box-shadow: 0 0 12px rgba(255,102,0,0.25); }
        .mode-btn.active-perm { background: rgba(0,255,102,0.14); border-color: var(--green); color: var(--green); box-shadow: 0 0 12px rgba(0,255,102,0.25); }
        .tab-btn.active-tab { background: rgba(0,243,255,0.14); border-color: var(--cyan); color: var(--cyan); box-shadow: 0 0 12px rgba(0,243,255,0.22); }

        .drop-zone {
            border: 2px dashed rgba(255,102,0,0.55); border-radius: 12px; padding: 24px 14px;
            text-align: center; cursor: pointer; background: rgba(255,255,255,0.02); transition: 0.25s; margin-bottom: 12px;
        }
        .drop-zone:hover, .drop-zone.dragover { border-color: var(--cyan); background: rgba(0,243,255,0.07); }

        .link-box-wrap {
            background: rgba(0,0,0,0.5); border: 1.5px solid rgba(0,243,255,0.35);
            border-radius: 12px; padding: 11px; margin-bottom: 12px;
        }
        .neon-input {
            width: 100%; background: rgba(0,0,0,0.65); border: 1px solid rgba(255,255,255,0.15);
            color: #fff; border-radius: 9px; padding: 8px 11px; font-size: 0.86rem; outline: none; transition: 0.2s;
        }
        .neon-input:focus { border-color: var(--cyan); box-shadow: 0 0 10px rgba(0,243,255,0.25); }

        .pro-opts-row { display: flex; flex-wrap: wrap; gap: 7px; margin-bottom: 11px; }
        .chip-toggle {
            display: inline-flex; align-items: center; gap: 5px;
            padding: 6px 10px; border-radius: 18px; font-size: 0.75rem; font-weight: 700;
            background: rgba(255,255,255,0.05); border: 1px solid rgba(255,255,255,0.16);
            color: #bbb; cursor: pointer; transition: 0.2s; user-select: none;
        }
        .chip-toggle.on {
            background: rgba(0,255,102,0.16); border-color: var(--green); color: var(--green);
            box-shadow: 0 0 10px rgba(0,255,102,0.25);
        }

        .privacy-hint {
            margin-top: 10px; padding: 8px 10px; border-radius: 9px;
            background: rgba(157, 0, 255, 0.12); border: 1px solid rgba(157, 0, 255, 0.35);
            color: #d8b4fe; font-size: 0.76rem; text-align: center;
        }

        .frame-tray {
            display: flex; flex-wrap: wrap; gap: 5px; justify-content: center;
            max-height: 98px; overflow-y: auto; padding: 6px 4px;
            background: rgba(0,0,0,0.35); border-radius: 10px;
            border: 1px solid rgba(255,255,255,0.08); margin: 8px 0;
        }
        .frame-tray::-webkit-scrollbar { width: 5px; }
        .frame-tray::-webkit-scrollbar-thumb { background: rgba(0,243,255,0.35); border-radius: 5px; }
        .frame-pill {
            padding: 4px 9px; border-radius: 15px; border: 1px solid rgba(255,255,255,0.15);
            background: rgba(255,255,255,0.04); color: #ccc; cursor: pointer;
            font-size: 0.72rem; font-weight: 700; transition: 0.18s;
        }
        .frame-pill:hover { border-color: var(--cyan); color: #fff; }
        .frame-pill.active {
            background: linear-gradient(45deg, var(--cyan), var(--purple));
            color: #fff; border-color: transparent; box-shadow: 0 0 10px rgba(0,243,255,0.45);
        }

        #styled-qr-canvas {
            max-width: 265px; max-height: 275px; width: auto; height: auto;
            border-radius: 12px; box-shadow: 0 8px 28px rgba(0,0,0,0.75);
            display: block; margin: 8px auto;
        }

        .studio-mini-bar { display: flex; align-items: center; justify-content: center; gap: 7px; flex-wrap: wrap; margin: 7px 0; }
        .opt-toggle-btn {
            background: rgba(255,255,255,0.06); border: 1px dashed rgba(255,255,255,0.24);
            color: #bbb; font-size: 0.73rem; font-weight: 700; padding: 5px 10px;
            border-radius: 14px; cursor: pointer; transition: 0.2s;
        }
        .opt-toggle-btn:hover, .opt-toggle-btn.open {
            border-color: var(--cyan); color: var(--cyan); background: rgba(0,243,255,0.1);
        }

        .progress-circle { width: 96px; height: 96px; border-radius: 50%; background: conic-gradient(var(--orange) 0%, #222 0%); display: flex; align-items: center; justify-content: center; margin: 12px auto; }
        .progress-circle-inner { width: 78px; height: 78px; border-radius: 50%; background: var(--bg); display: flex; align-items: center; justify-content: center; font-size: 1.3rem; font-weight: bold; color: var(--orange); }

        .file-list-item {
            padding: 9px 11px; background: rgba(0,0,0,0.55); border-radius: 9px; margin-bottom: 8px;
            border-left: 4px solid var(--cyan); display: flex; justify-content: space-between;
            align-items: center; gap: 8px; position: relative; z-index: 2;
        }
        .badge { display: inline-block; padding: 3px 8px; border-radius: 6px; font-size: 0.68rem; font-weight: 800; text-transform: uppercase; letter-spacing: 0.4px; }
        .badge-perm { background: rgba(0,255,102,0.16); color: var(--green); border: 1px solid var(--green); }
        .badge-temp { background: rgba(255,102,0,0.16); color: var(--orange); border: 1px solid var(--orange); }
        .badge-cloud { background: rgba(0,243,255,0.14); color: var(--cyan); border: 1px solid var(--cyan); }
        .badge-priv { background: rgba(157,0,255,0.18); color: #d8b4fe; border: 1px solid var(--purple); }

        @keyframes blink { 0% { opacity: 1; } 50% { opacity: 0.3; } 100% { opacity: 1; } }
        .blinking-text { animation: blink 1.5s infinite; color: var(--orange); text-align: center; margin-top: 8px; font-weight: bold; font-size: 0.9rem; }

        .gift-stage {
            text-align: center; padding: 34px 20px; cursor: pointer;
            background: radial-gradient(circle at center, rgba(255,0,127,0.22), rgba(15,10,30,0.96));
            border-radius: 22px; border: 2px solid var(--gold);
            box-shadow: 0 0 45px rgba(255,0,127,0.35);
            transition: transform 0.3s ease, opacity 0.4s ease;
        }
        .gift-box-icon {
            font-size: 6rem; display: inline-block;
            animation: giftBounce 1.4s ease-in-out infinite;
            filter: drop-shadow(0 0 25px rgba(255,215,0,0.65));
        }
        @keyframes giftBounce {
            0%, 100% { transform: translateY(0) rotate(0deg) scale(1); }
            30% { transform: translateY(-14px) rotate(-5deg) scale(1.06); }
            60% { transform: translateY(-6px) rotate(5deg) scale(1.04); }
        }
        .gift-stage.opening { transform: scale(1.22); opacity: 0; }
        #confetti-canvas { position: fixed; inset: 0; pointer-events: none; z-index: 9999; }

        @media (max-width: 820px) { .grid-container { grid-template-columns: 1fr; } }
    </style>
</head>
<body>

    <canvas id="neuron-bg"></canvas>

    <div class="app-layer">
    {% if mode == 'laptop' %}

    <div id="home-view" class="home-wrap">
        <div class="hero-brand">⚛️ NEON CLOUD VAULT ⚛️</div>
        <div class="home-container">
            <div class="big-circle circle-receive" onclick="openReceive()">
                <h1 style="color:var(--cyan);">📥</h1>
                <h2>RECEIVE</h2>
            </div>
            <div class="big-circle circle-send" onclick="openSend()">
                <h1 style="color:var(--orange);">📤</h1>
                <h2>SEND</h2>
            </div>
        </div>
    </div>

    <!-- ================= RECEIVE VIEW (EYE-PRIVACY PIN + INSTANT-SCAN QR) ================= -->
    <div id="receive-view" style="display:none; width:100%; max-width:1020px;">
        <button class="btn-action" style="background:#444; color:#fff; margin-bottom: 14px;" onclick="goHome()">🔙 MAIN MENU</button>
        <div class="grid-container">
            <div class="box box-cyan" style="text-align:center;">
                <h2 style="color:var(--cyan); text-align:center;">SCAN TO SEND FILES TO LAPTOP</h2>

                <div class="pin-privacy-bar">
                    <div class="pin-display" id="receive-pin" style="color:var(--cyan);">••••</div>
                    <div class="pin-controls">
                        <button type="button" class="pin-icon-btn" id="eye-receive-btn" title="Show/Hide PIN (Auto-hides in 5s)" onclick="togglePinVisibility('receive')">👁️</button>
                        <button type="button" class="pin-icon-btn" title="Copy PIN silently" onclick="copyPin('receive')">📋</button>
                        <button type="button" class="pin-icon-btn" title="Generate New PIN" onclick="refreshPin('receive')">🔄</button>
                    </div>
                </div>
                <div id="receive-pin-hint" class="pin-hint">🔒 PIN hidden — tap 👁️ to view (auto-hides in 5s)</div>

                <div style="margin-top:8px;">
                    <div class="qr-white-frame">
                        <img id="qr-receive-img" src="" alt="Receive QR Code">
                    </div>
                    <div style="display:flex; gap:10px; justify-content:center; flex-wrap:wrap; margin-top:16px;">
                        <button class="btn-action btn-down" onclick="downloadQR('qr-receive-img', 'Receive')">⬇️ SAVE</button>
                        <button class="btn-action btn-view" onclick="shareQR('qr-receive-img')">🔗 SHARE</button>
                        <button class="btn-action" style="background:var(--purple); color:#fff;" onclick="copyReceiveLink()">📋 COPY LINK</button>
                    </div>
                </div>
            </div>
            <div style="display:flex; flex-direction:column; gap:16px;">
                <div class="box box-purple">
                    <div class="radar-scan-line"></div>
                    <h2 style="color:var(--purple)">📡 CONNECTED RADAR</h2>
                    <ul id="device-list" style="list-style:none; color:#ddd; font-size:1rem; position:relative; z-index:2;">
                        <li>Scanning network...</li>
                    </ul>
                </div>
                <div class="box box-pink" style="flex-grow:1;">
                    <h2 style="color:var(--pink)">📥 CLOUD FILES RECEIVED</h2>
                    <div id="file-list" style="height:200px; overflow-y:auto; padding-right:5px;">
                        <p style="color:#555; font-style:italic;">Listening for files...</p>
                    </div>
                </div>
            </div>
        </div>
    </div>

    <!-- ================= PRIVATE ZERO-HISTORY SEND VIEW ================= -->
    <div id="send-view" style="display:none; width:100%; max-width:960px; margin:auto;">
        <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:14px; flex-wrap:wrap; gap:8px;">
            <button class="btn-action" style="background:#444; color:#fff;" onclick="goHome()">🔙 MAIN MENU</button>
            <div style="display:flex; gap:6px; flex-wrap:wrap;">
                <span class="badge badge-priv">🕵️ ZERO-HISTORY PRIVACY</span>
                <span class="badge {{ 'badge-perm' if storage_mode == 'supabase' else 'badge-cloud' }}">
                    {{ '☁️ SUPABASE CLOUD LIVE' if storage_mode == 'supabase' else '💾 LOCAL SQLITE' }}
                </span>
            </div>
        </div>

        <div class="grid-container">
            <div class="box box-orange" id="send-creator-box">
                <h2 id="send-header-title" style="color:var(--orange); text-align:center;">📤 SEND VIA QR</h2>

                <div class="switch-row">
                    <button class="mode-btn active-temp" id="btn-mode-temp" onclick="setShareMode('temp')">⏱️ ONE-TIME (PIN)</button>
                    <button class="mode-btn" id="btn-mode-perm" onclick="setShareMode('permanent')">♾️ PERMANENT QR</button>
                </div>

                <div class="switch-row">
                    <button class="tab-btn active-tab" id="tab-file" onclick="setContentType('file')">📁 FILE</button>
                    <button class="tab-btn" id="tab-link" onclick="setContentType('link')">🔗 LINK</button>
                </div>

                <div id="panel-file">
                    <input type="file" id="share-input" multiple style="display:none;" onchange="handleSendFilesPicked(this.files)">
                    <div class="drop-zone" id="send-drop-zone" onclick="document.getElementById('share-input').click()">
                        <div style="font-size:2rem;">📂</div>
                        <p style="color:#ddd; font-weight:600; font-size:0.86rem; margin-top:4px;">Drop Files Here or Click to Browse</p>
                        <p id="selected-files-summary" style="color:var(--cyan); font-size:0.78rem; margin-top:5px;"></p>
                    </div>
                </div>

                <div id="panel-link" style="display:none;">
                    <div class="link-box-wrap">
                        <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:7px;">
                            <span style="font-size:0.75rem; color:var(--cyan); font-weight:700;">🔗 PASTE LINK(S)</span>
                            <button type="button" class="btn-action btn-view" style="padding:4px 8px; font-size:0.7rem;" onclick="pasteLinkFromClipboard()">📋 PASTE</button>
                        </div>
                        <textarea id="share-links-input" class="neon-input" rows="2" placeholder="https://youtube.com/..."></textarea>
                    </div>
                </div>

                <div id="perm-pro-options" style="display:none;">
                    <div class="pro-opts-row">
                        <span class="chip-toggle" id="chip-lock" onclick="toggleProOption('lock')">🔒 Password Lock</span>
                        <span class="chip-toggle" id="chip-unwrap" onclick="toggleProOption('unwrap')">🎁 Gift Unwrap</span>
                        <span class="chip-toggle" id="chip-redirect" style="display:none;" onclick="toggleProOption('redirect')">⚡ Direct Open</span>
                    </div>
                    <div id="password-input-wrap" style="display:none; margin-bottom:11px;">
                        <input type="password" id="vault-password-input" class="neon-input" placeholder="Set optional password for this QR...">
                    </div>
                </div>

                <button class="btn" id="generate-qr-btn" onclick="uploadToPhone()" style="background: linear-gradient(45deg, var(--orange), var(--pink));">
                    🚀 GENERATE ONE-TIME QR
                </button>

                <div id="perm-privacy-note" class="privacy-hint" style="display:none;">
                    🔒 Private Mode: Generated QR is never listed anywhere. Save/Download it right after creation!
                </div>

                <div id="processing-state" style="display:none; text-align:center;">
                    <div class="blinking-text">⏳ UPLOADING TO VAULT...</div>
                    <div id="laptop-progress" class="progress-circle">
                        <div class="progress-circle-inner" id="laptop-progress-text">0%</div>
                    </div>
                </div>
            </div>

            <div class="box box-cyan" id="qr-studio-box" style="text-align:center;">
                <h2 style="color:var(--cyan);">🎨 QR STUDIO (30 FRAMES)</h2>

                <div id="qr-placeholder" style="padding: 55px 15px; color:#666; font-style:italic; font-size:0.88rem;">
                    Select a File or Link and hit <b>Generate</b> to style your QR with 30 frames & custom center photo!
                </div>

                <div id="qr-share-section" style="display:none;">
                    <div id="qr-mode-badge-wrap" style="margin-bottom:4px; display:flex; gap:5px; justify-content:center; flex-wrap:wrap;"></div>

                    <!-- EYE-PRIVACY PIN FOR ONE-TIME SEND -->
                    <div id="pin-wrapper" style="display:none;">
                        <div class="pin-privacy-bar">
                            <div class="pin-display" id="send-pin" style="color:var(--orange);">••••</div>
                            <div class="pin-controls">
                                <button type="button" class="pin-icon-btn" id="eye-send-btn" title="Show/Hide PIN (Auto-hides in 5s)" onclick="togglePinVisibility('send')">👁️</button>
                                <button type="button" class="pin-icon-btn" title="Copy PIN silently" onclick="copyPin('send')">📋</button>
                                <button type="button" class="pin-icon-btn" title="Generate New PIN" onclick="refreshPin('send')">🔄</button>
                            </div>
                        </div>
                        <div id="send-pin-hint" class="pin-hint">🔒 PIN hidden — tap 👁️ to view (auto-hides in 5s)</div>
                    </div>

                    <div class="frame-tray" id="frame-tray"></div>

                    <canvas id="styled-qr-canvas" width="600" height="600"></canvas>

                    <input type="file" id="center-logo-input" accept="image/*" style="display:none;" onchange="handleCenterLogoPicked(this.files[0])">
                    <div class="studio-mini-bar">
                        <button type="button" class="opt-toggle-btn" id="opt-text-btn" onclick="toggleOptionalText()">✏️ Text (Optional)</button>
                        <button type="button" class="opt-toggle-btn" id="logo-pick-btn" onclick="document.getElementById('center-logo-input').click()">🖼️ Center Photo</button>
                        <button type="button" class="opt-toggle-btn" id="logo-clear-btn" style="display:none; border-color:#ff3b5c; color:#ff3b5c;" onclick="clearCenterLogo()">✖ Logo</button>
                    </div>

                    <div id="opt-text-wrap" style="display:none; max-width:290px; margin:0 auto 8px;">
                        <input type="text" id="qr-caption-input" class="neon-input" style="text-align:center; padding:6px 10px; font-size:0.82rem;" placeholder="Optional text on QR" maxlength="26" oninput="redrawStyledQR()">
                    </div>

                    <div style="display:flex; gap:8px; justify-content:center; flex-wrap:wrap; margin-top:8px;">
                        <button class="btn-action btn-down" onclick="downloadStyledQR()">⬇️ SAVE HD</button>
                        <button class="btn-action btn-view" onclick="shareStyledQR()">🔗 SHARE</button>
                        <button class="btn-action" style="background:var(--purple); color:#fff;" onclick="copyCurrentVaultLink()">📋 COPY LINK</button>
                    </div>
                </div>
            </div>
        </div>
    </div>

    <script>
        const socket = io();
        let currentShareMode = 'temp';
        let currentContentType = 'file';
        let selectedFilesList = [];
        let activeQRImage = null;
        let activeLogoImage = null;
        let activeQRFrame = 'gift';
        let activeQRUrl = '';
        let activeQRMode = 'temp';
        let receiveShareUrl = '';

        // ============== PIN PRIVACY SHIELD STATE ==============
        const pinStore = { receive: '', send: '' };
        const pinVisible = { receive: false, send: false };
        const pinIntervals = { receive: null, send: null };

        function hidePin(type, customHint) {
            if (pinIntervals[type]) {
                clearInterval(pinIntervals[type]);
                pinIntervals[type] = null;
            }
            pinVisible[type] = false;
            const disp = document.getElementById(type === 'receive' ? 'receive-pin' : 'send-pin');
            const eyeBtn = document.getElementById(type === 'receive' ? 'eye-receive-btn' : 'eye-send-btn');
            const hint = document.getElementById(type === 'receive' ? 'receive-pin-hint' : 'send-pin-hint');
            if (disp) disp.innerText = '••••';
            if (eyeBtn) {
                eyeBtn.innerText = '👁️';
                eyeBtn.classList.remove('active-eye');
            }
            if (hint) {
                hint.classList.remove('alert-warn');
                hint.innerText = customHint || '🔒 PIN hidden — tap 👁️ to view (auto-hides in 5s)';
            }
        }

        function togglePinVisibility(type) {
            if (!pinStore[type]) return;
            if (pinVisible[type]) {
                hidePin(type);
                return;
            }
            pinVisible[type] = true;
            const disp = document.getElementById(type === 'receive' ? 'receive-pin' : 'send-pin');
            const eyeBtn = document.getElementById(type === 'receive' ? 'eye-receive-btn' : 'eye-send-btn');
            const hint = document.getElementById(type === 'receive' ? 'receive-pin-hint' : 'send-pin-hint');

            disp.innerText = pinStore[type];
            eyeBtn.innerText = '🙈';
            eyeBtn.classList.add('active-eye');

            let secsLeft = 5;
            hint.classList.remove('alert-warn');
            hint.innerText = `👁️ Visible — auto-hiding in ${secsLeft}s`;

            if (pinIntervals[type]) clearInterval(pinIntervals[type]);
            pinIntervals[type] = setInterval(() => {
                secsLeft--;
                if (secsLeft <= 0) {
                    hidePin(type);
                } else {
                    hint.innerText = `👁️ Visible — auto-hiding in ${secsLeft}s`;
                }
            }, 1000);
        }

        function copyPin(type) {
            if (!pinStore[type]) return;
            navigator.clipboard.writeText(pinStore[type]).then(() => {
                const hint = document.getElementById(type === 'receive' ? 'receive-pin-hint' : 'send-pin-hint');
                if (hint) {
                    hint.classList.remove('alert-warn');
                    hint.innerText = '✅ PIN copied silently (still hidden on screen)';
                    setTimeout(() => {
                        if (!pinVisible[type]) hint.innerText = '🔒 PIN hidden — tap 👁️ to view (auto-hides in 5s)';
                    }, 2500);
                }
            });
        }

        function refreshPin(type) {
            const action = type === 'receive' ? 'receive' : 'share';
            fetch(`/api/refresh_pin/${action}`, { method: 'POST' })
            .then(r => r.json())
            .then(data => {
                if (data.status === 'success') {
                    pinStore[type] = data.pin;
                    hidePin(type, '✨ New PIN generated & hidden! Old PIN is now invalid.');
                }
            });
        }

        // Auto-hide PIN immediately if user switches tab or leaves window
        window.addEventListener('blur', () => { hidePin('receive'); hidePin('send'); });
        document.addEventListener('visibilitychange', () => {
            if (document.hidden) { hidePin('receive'); hidePin('send'); }
        });

        socket.on('pin_security_alert', data => {
            const type = data.action === 'receive' ? 'receive' : 'send';
            hidePin(type);
            const hint = document.getElementById(type === 'receive' ? 'receive-pin-hint' : 'send-pin-hint');
            if (hint) {
                hint.classList.add('alert-warn');
                hint.innerText = '⚠️ 5 wrong PIN tries blocked! Tap 🔄 to generate a fresh PIN.';
            }
        });

        const proState = { lock: false, unwrap: false, redirect: false };

        const FRAMES_LIST = [
            ['gift', '🎁 Gift'],
            ['toffee', '🍬 Toffee'],
            ['chocolate', '🍫 Chocolate'],
            ['coffee', '☕ Coffee'],
            ['love', '💌 Letter'],
            ['ticket', '🎟️ Ticket'],
            ['cyber', '⚡ Cyber'],
            ['gamer', '🎮 Gamer'],
            ['royal', '👑 Royal'],
            ['phone', '📱 Phone'],
            ['floral', '🌸 Floral'],
            ['polaroid', '📸 Polaroid'],
            ['pizza', '🍕 Pizza'],
            ['birthday', '🎂 Birthday'],
            ['vinyl', '💿 Vinyl'],
            ['galaxy', '🚀 Galaxy'],
            ['film', '🎞️ Film'],
            ['badge', '🪪 ID Card'],
            ['card', '💳 Metal Card'],
            ['music', '🎵 Music'],
            ['beach', '🌴 Beach'],
            ['butterfly', '🦋 Glow'],
            ['fire', '🔥 Fire'],
            ['ice', '❄️ Ice'],
            ['diamond', '💎 Diamond'],
            ['festive', '🪔 Festive'],
            ['campus', '📓 Study'],
            ['stamp', '📮 Stamp'],
            ['rainbow', '🌈 Rainbow'],
            ['minimal', '🖤 Minimal']
        ];

        (function initFrameTray() {
            const tray = document.getElementById('frame-tray');
            FRAMES_LIST.forEach(([key, label]) => {
                const btn = document.createElement('button');
                btn.type = 'button';
                btn.className = 'frame-pill' + (key === activeQRFrame ? ' active' : '');
                btn.textContent = label;
                btn.onclick = () => selectFrame(key, btn);
                tray.appendChild(btn);
            });
        })();

        socket.on('clear_files', () => {
            document.getElementById('file-list').innerHTML = '<p style="color:#555; font-style:italic;">Listening for files...</p>';
        });

        function escapeHtml(str) {
            return String(str).replace(/[&<>"']/g, m => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]));
        }

        function goHome() {
            hidePin('receive');
            hidePin('send');
            document.getElementById('home-view').style.display = 'flex';
            document.getElementById('receive-view').style.display = 'none';
            document.getElementById('send-view').style.display = 'none';
            activeQRImage = null;
            activeQRUrl = '';
            document.getElementById('qr-share-section').style.display = 'none';
            document.getElementById('qr-placeholder').style.display = 'block';
        }

        function openReceive() {
            document.getElementById('home-view').style.display = 'none';
            document.getElementById('receive-view').style.display = 'block';
            hidePin('receive');
            fetch('/api/qr/receive?reset=1').then(r => r.json()).then(data => {
                pinStore.receive = data.pin;
                hidePin('receive');
                document.getElementById('qr-receive-img').src = data.qr;
                receiveShareUrl = data.url;
            });
            fetchReceivedFiles();
        }

        function copyReceiveLink() {
            if (receiveShareUrl) {
                navigator.clipboard.writeText(receiveShareUrl).then(() => alert("Receive Link Copied! 📋"));
            }
        }

        function openSend() {
            document.getElementById('home-view').style.display = 'none';
            document.getElementById('send-view').style.display = 'block';
        }

        function setShareMode(mode) {
            currentShareMode = mode;
            const btnTemp = document.getElementById('btn-mode-temp');
            const btnPerm = document.getElementById('btn-mode-perm');
            const box = document.getElementById('send-creator-box');
            const genBtn = document.getElementById('generate-qr-btn');
            const header = document.getElementById('send-header-title');
            const proOpts = document.getElementById('perm-pro-options');
            const privNote = document.getElementById('perm-privacy-note');

            if (mode === 'permanent') {
                btnTemp.className = 'mode-btn';
                btnPerm.className = 'mode-btn active-perm';
                box.className = 'box box-green';
                header.style.color = 'var(--green)';
                genBtn.style.background = 'linear-gradient(45deg, #00c853, #00f3ff)';
                genBtn.style.color = '#000';
                genBtn.innerText = '♾️ GENERATE PERMANENT QR';
                proOpts.style.display = 'block';
                privNote.style.display = 'block';
            } else {
                btnTemp.className = 'mode-btn active-temp';
                btnPerm.className = 'mode-btn';
                box.className = 'box box-orange';
                header.style.color = 'var(--orange)';
                genBtn.style.background = 'linear-gradient(45deg, var(--orange), var(--pink))';
                genBtn.style.color = '#fff';
                genBtn.innerText = '🚀 GENERATE ONE-TIME QR';
                proOpts.style.display = 'none';
                privNote.style.display = 'none';
            }
            updateRedirectChipVisibility();
        }

        function setContentType(type) {
            currentContentType = type;
            document.getElementById('tab-file').className = type === 'file' ? 'tab-btn active-tab' : 'tab-btn';
            document.getElementById('tab-link').className = type === 'link' ? 'tab-btn active-tab' : 'tab-btn';
            document.getElementById('panel-file').style.display = type === 'file' ? 'block' : 'none';
            document.getElementById('panel-link').style.display = type === 'link' ? 'block' : 'none';
            updateRedirectChipVisibility();
        }

        function updateRedirectChipVisibility() {
            const chip = document.getElementById('chip-redirect');
            chip.style.display = (currentShareMode === 'permanent' && currentContentType === 'link') ? 'inline-flex' : 'none';
        }

        function toggleProOption(key) {
            proState[key] = !proState[key];
            document.getElementById('chip-' + key).classList.toggle('on', proState[key]);
            if (key === 'lock') {
                document.getElementById('password-input-wrap').style.display = proState.lock ? 'block' : 'none';
                if (proState.lock) document.getElementById('vault-password-input').focus();
            }
        }

        async function pasteLinkFromClipboard() {
            try {
                const txt = await navigator.clipboard.readText();
                if (txt) {
                    const el = document.getElementById('share-links-input');
                    el.value = el.value.trim() ? (el.value.trim() + '\n' + txt.trim()) : txt.trim();
                    el.focus();
                }
            } catch (e) {
                alert("Press Ctrl+V to paste your link.");
            }
        }

        function toggleOptionalText() {
            const wrap = document.getElementById('opt-text-wrap');
            const btn = document.getElementById('opt-text-btn');
            const show = wrap.style.display === 'none';
            wrap.style.display = show ? 'block' : 'none';
            btn.classList.toggle('open', show);
            if (show) document.getElementById('qr-caption-input').focus();
        }

        function handleCenterLogoPicked(file) {
            if (!file) return;
            const reader = new FileReader();
            reader.onload = e => {
                const img = new Image();
                img.onload = () => {
                    activeLogoImage = img;
                    document.getElementById('logo-pick-btn').classList.add('open');
                    document.getElementById('logo-clear-btn').style.display = 'inline-block';
                    redrawStyledQR();
                };
                img.src = e.target.result;
            };
            reader.readAsDataURL(file);
        }

        function clearCenterLogo() {
            activeLogoImage = null;
            document.getElementById('center-logo-input').value = '';
            document.getElementById('logo-pick-btn').classList.remove('open');
            document.getElementById('logo-clear-btn').style.display = 'none';
            redrawStyledQR();
        }

        const dropZone = document.getElementById('send-drop-zone');
        ['dragenter', 'dragover'].forEach(evt => dropZone.addEventListener(evt, e => { e.preventDefault(); dropZone.classList.add('dragover'); }));
        ['dragleave', 'drop'].forEach(evt => dropZone.addEventListener(evt, e => { e.preventDefault(); dropZone.classList.remove('dragover'); }));
        dropZone.addEventListener('drop', e => { if (e.dataTransfer.files?.length) handleSendFilesPicked(e.dataTransfer.files); });

        function handleSendFilesPicked(fileList) {
            selectedFilesList = Array.from(fileList);
            const summary = document.getElementById('selected-files-summary');
            if (!selectedFilesList.length) summary.innerText = '';
            else {
                const names = selectedFilesList.slice(0, 2).map(f => f.name).join(', ');
                const extra = selectedFilesList.length > 2 ? ` +${selectedFilesList.length - 2} more` : '';
                summary.innerText = `✅ ${selectedFilesList.length} file(s): ${names}${extra}`;
            }
        }

        function uploadToPhone() {
            const linksVal = document.getElementById('share-links-input').value.trim();
            if (currentContentType === 'file' && !selectedFilesList.length) return alert("Drop or select a file first!");
            if (currentContentType === 'link' && !linksVal) return alert("Paste a link first!");

            const btn = document.getElementById('generate-qr-btn');
            const processState = document.getElementById('processing-state');
            const progressContainer = document.getElementById('laptop-progress');
            const progressText = document.getElementById('laptop-progress-text');

            btn.style.display = 'none';
            processState.style.display = 'block';

            const fd = new FormData();
            fd.append('mode', currentShareMode);
            fd.append('content_type', currentContentType);
            fd.append('caption', document.getElementById('qr-caption-input').value.trim());

            if (currentShareMode === 'permanent') {
                fd.append('password', proState.lock ? document.getElementById('vault-password-input').value.trim() : '');
                fd.append('unwrap_anim', proState.unwrap ? '1' : '0');
                fd.append('direct_redirect', (proState.redirect && currentContentType === 'link') ? '1' : '0');
            }

            if (currentContentType === 'file') selectedFilesList.forEach(f => fd.append('files', f));
            else fd.append('links', linksVal);

            const xhr = new XMLHttpRequest();
            xhr.open('POST', '/api/share_to_phone', true);

            xhr.upload.onprogress = e => {
                if (e.lengthComputable) {
                    const p = Math.round((e.loaded / e.total) * 100);
                    progressText.innerText = p + "%";
                    progressContainer.style.background = `conic-gradient(var(--orange) ${p}%, #222 ${p}%)`;
                }
            };

            xhr.onload = () => {
                processState.style.display = 'none';
                progressText.innerText = "0%";
                progressContainer.style.background = `conic-gradient(var(--orange) 0%, #222 0%)`;
                btn.style.display = 'block';
                try {
                    const res = JSON.parse(xhr.responseText);
                    if (xhr.status !== 200 || res.status !== 'success') return alert(res.msg || "Upload failed!");
                    showQRInStudio(res);
                    selectedFilesList = [];
                    document.getElementById('share-input').value = '';
                    document.getElementById('selected-files-summary').innerText = '';
                    document.getElementById('share-links-input').value = '';
                    document.getElementById('vault-password-input').value = '';
                    if (res.mode !== 'permanent') socket.emit('notify_upload');
                } catch (err) { alert("Processing error!"); }
            };
            xhr.onerror = () => { processState.style.display = 'none'; btn.style.display = 'block'; alert("Network error!"); };
            xhr.send(fd);
        }

        function showQRInStudio(data) {
            activeQRUrl = data.url;
            activeQRMode = data.mode;
            if (typeof data.caption === 'string') document.getElementById('qr-caption-input').value = data.caption;

            document.getElementById('qr-placeholder').style.display = 'none';
            document.getElementById('qr-share-section').style.display = 'block';

            const badgeWrap = document.getElementById('qr-mode-badge-wrap');
            const pinWrap = document.getElementById('pin-wrapper');

            if (data.mode === 'permanent') {
                let badges = '<span class="badge badge-perm">♾️ PERMANENT</span>';
                if (data.locked) badges += '<span class="badge badge-temp">🔒 LOCKED</span>';
                if (data.unwrap) badges += '<span class="badge badge-cloud">🎁 UNWRAP</span>';
                if (data.direct) badges += '<span class="badge badge-cloud">⚡ DIRECT</span>';
                badgeWrap.innerHTML = badges;
                pinWrap.style.display = 'none';
            } else {
                badgeWrap.innerHTML = '<span class="badge badge-temp">⏱️ ONE-TIME (60s)</span>';
                pinWrap.style.display = 'block';
                pinStore.send = data.pin;
                hidePin('send');
            }

            const img = new Image();
            img.onload = () => { activeQRImage = img; redrawStyledQR(); };
            img.src = data.qr;
        }

        function selectFrame(frameName, btnEl) {
            activeQRFrame = frameName;
            document.querySelectorAll('.frame-pill').forEach(b => b.classList.remove('active'));
            if (btnEl) btnEl.classList.add('active');
            redrawStyledQR();
        }

        // ============== CANVAS HELPERS + CENTER LOGO ENGINE ==============
        function drawRoundRect(ctx, x, y, w, h, r) {
            ctx.beginPath();
            ctx.moveTo(x + r, y); ctx.lineTo(x + w - r, y);
            ctx.quadraticCurveTo(x + w, y, x + w, y + r);
            ctx.lineTo(x + w, y + h - r);
            ctx.quadraticCurveTo(x + w, y + h, x + w - r, y + h);
            ctx.lineTo(x + r, y + h);
            ctx.quadraticCurveTo(x, y + h, x, y + h - r);
            ctx.lineTo(x, y + r);
            ctx.quadraticCurveTo(x, y, x + r, y);
            ctx.closePath();
        }

        function drawQRWithLogo(ctx, qrImg, x, y, size) {
            ctx.drawImage(qrImg, x, y, size, size);
            if (!activeLogoImage) return;

            const box = Math.round(size * 0.24);
            const cx = x + size / 2;
            const cy = y + size / 2;
            const pad = 6;

            ctx.save();
            ctx.shadowColor = 'rgba(0,0,0,0.28)';
            ctx.shadowBlur = 10;
            drawRoundRect(ctx, cx - box/2 - pad, cy - box/2 - pad, box + pad*2, box + pad*2, 16);
            ctx.fillStyle = '#ffffff';
            ctx.fill();
            ctx.restore();

            ctx.save();
            drawRoundRect(ctx, cx - box/2, cy - box/2, box, box, 12);
            ctx.clip();
            const iw = activeLogoImage.width, ih = activeLogoImage.height;
            const scale = Math.max(box / iw, box / ih);
            const dw = iw * scale, dh = ih * scale;
            ctx.drawImage(activeLogoImage, cx - dw/2, cy - dh/2, dw, dh);
            ctx.restore();

            ctx.lineWidth = 2.5;
            ctx.strokeStyle = '#0b0b18';
            drawRoundRect(ctx, cx - box/2, cy - box/2, box, box, 12);
            ctx.stroke();
        }

        function drawThemeCard(ctx, W, H, qrImg, label, cfg) {
            const bg = ctx.createLinearGradient(0, 0, W, H);
            cfg.bg.forEach((c, i) => bg.addColorStop(i / (cfg.bg.length - 1), c));
            ctx.fillStyle = bg;
            ctx.fillRect(0, 0, W, H);

            if (cfg.pattern === 'dots') {
                ctx.fillStyle = 'rgba(255,255,255,0.12)';
                for (let x = 25; x < W; x += 36)
                    for (let y = 25; y < H; y += 36) { ctx.beginPath(); ctx.arc(x, y, 3, 0, Math.PI*2); ctx.fill(); }
            } else if (cfg.pattern === 'stars') {
                ctx.fillStyle = 'rgba(255,255,255,0.75)';
                for (let i = 0; i < 45; i++) {
                    const sx = (i * 97) % W, sy = (i * 131) % H, sr = (i % 3) + 1.2;
                    ctx.beginPath(); ctx.arc(sx, sy, sr, 0, Math.PI*2); ctx.fill();
                }
            } else if (cfg.pattern === 'stripes') {
                ctx.strokeStyle = 'rgba(255,255,255,0.10)'; ctx.lineWidth = 16;
                for (let i = -H; i < W + H; i += 48) { ctx.beginPath(); ctx.moveTo(i, 0); ctx.lineTo(i + H, H); ctx.stroke(); }
            } else if (cfg.pattern === 'waves') {
                ctx.fillStyle = 'rgba(255,255,255,0.16)';
                ctx.beginPath(); ctx.moveTo(0, H-120);
                ctx.bezierCurveTo(W*0.33, H-180, W*0.66, H-60, W, H-130);
                ctx.lineTo(W, H); ctx.lineTo(0, H); ctx.closePath(); ctx.fill();
            }

            ctx.save();
            if (cfg.glow) { ctx.shadowColor = cfg.accent; ctx.shadowBlur = 22; }
            ctx.strokeStyle = cfg.accent; ctx.lineWidth = cfg.borderW || 6;
            drawRoundRect(ctx, 24, 24, W - 48, H - 48, 28);
            ctx.stroke();
            ctx.restore();

            if (cfg.corners) {
                ctx.font = '38px Segoe UI'; ctx.textAlign = 'center';
                ctx.fillText(cfg.corners[0], 68, 78);
                ctx.fillText(cfg.corners[1], W - 68, 78);
                ctx.fillText(cfg.corners[2], 68, H - 46);
                ctx.fillText(cfg.corners[3], W - 68, H - 46);
            }

            if (cfg.header) {
                ctx.fillStyle = cfg.headerColor || cfg.accent;
                ctx.font = '900 24px Segoe UI, sans-serif'; ctx.textAlign = 'center';
                ctx.fillText(cfg.header, W/2, 82);
            }

            const qy = cfg.header ? 115 : 108;
            ctx.save();
            ctx.shadowColor = 'rgba(0,0,0,0.4)'; ctx.shadowBlur = 24; ctx.shadowOffsetY = 8;
            drawRoundRect(ctx, 115, qy, 370, 370, 24);
            ctx.fillStyle = '#ffffff'; ctx.fill();
            ctx.restore();
            ctx.lineWidth = 4; ctx.strokeStyle = cfg.accent;
            drawRoundRect(ctx, 115, qy, 370, 370, 24); ctx.stroke();

            drawQRWithLogo(ctx, qrImg, 137, qy + 22, 326);

            if (label) {
                drawRoundRect(ctx, 82, qy + 402, 436, 76, 18);
                ctx.fillStyle = cfg.pillBg || 'rgba(0,0,0,0.72)'; ctx.fill();
                ctx.lineWidth = 2.5; ctx.strokeStyle = cfg.accent; ctx.stroke();
                ctx.fillStyle = cfg.pillText || '#ffffff';
                ctx.font = '900 27px Segoe UI, sans-serif'; ctx.textAlign = 'center';
                ctx.fillText((cfg.icon ? cfg.icon + ' ' : '') + label, W/2, qy + 449);
            }
        }

        function redrawStyledQR() {
            if (!activeQRImage) return;
            const canvas = document.getElementById('styled-qr-canvas');
            const ctx = canvas.getContext('2d');
            const label = document.getElementById('qr-caption-input').value.trim().slice(0, 26);
            const H600 = label ? 660 : 590;

            switch (activeQRFrame) {
                case 'gift':
                    canvas.width = 600; canvas.height = label ? 685 : 595;
                    drawGiftFrame(ctx, canvas.width, canvas.height, activeQRImage, label); break;
                case 'toffee':
                    canvas.width = 760; canvas.height = 460;
                    drawToffeeFrame(ctx, 760, 460, activeQRImage, label); break;
                case 'chocolate':
                    canvas.width = 600; canvas.height = label ? 700 : 620;
                    drawChocolateFrame(ctx, canvas.width, canvas.height, activeQRImage, label); break;
                case 'coffee':
                    canvas.width = 600; canvas.height = 700;
                    drawCoffeeFrame(ctx, 600, 700, activeQRImage, label); break;
                case 'love':
                    canvas.width = 600; canvas.height = label ? 675 : 600;
                    drawLoveFrame(ctx, canvas.width, canvas.height, activeQRImage, label); break;
                case 'ticket':
                    canvas.width = 740; canvas.height = 440;
                    drawTicketFrame(ctx, 740, 440, activeQRImage, label); break;
                case 'phone':
                    canvas.width = 520; canvas.height = 700;
                    drawPhoneFrame(ctx, 520, 700, activeQRImage, label); break;
                case 'polaroid':
                    canvas.width = 600; canvas.height = 700;
                    drawPolaroidFrame(ctx, 600, 700, activeQRImage, label); break;
                case 'vinyl':
                    canvas.width = 620; canvas.height = label ? 680 : 620;
                    drawVinylFrame(ctx, canvas.width, canvas.height, activeQRImage, label); break;
                case 'film':
                    canvas.width = 600; canvas.height = label ? 680 : 600;
                    drawFilmFrame(ctx, canvas.width, canvas.height, activeQRImage, label); break;
                case 'card':
                    canvas.width = 740; canvas.height = 460;
                    drawCreditCardFrame(ctx, 740, 460, activeQRImage, label); break;
                case 'music':
                    canvas.width = 580; canvas.height = 700;
                    drawMusicPlayerFrame(ctx, 580, 700, activeQRImage, label); break;
                case 'badge':
                    canvas.width = 560; canvas.height = 700;
                    drawIdBadgeFrame(ctx, 560, 700, activeQRImage, label); break;
                case 'campus':
                    canvas.width = 600; canvas.height = label ? 680 : 600;
                    drawNotebookFrame(ctx, canvas.width, canvas.height, activeQRImage, label); break;
                case 'stamp':
                    canvas.width = 600; canvas.height = label ? 680 : 600;
                    drawStampFrame(ctx, canvas.width, canvas.height, activeQRImage, label); break;
                case 'pizza':
                    canvas.width = 600; canvas.height = label ? 680 : 600;
                    drawPizzaBoxFrame(ctx, canvas.width, canvas.height, activeQRImage, label); break;
                case 'cyber':
                    canvas.width = 600; canvas.height = H600;
                    drawThemeCard(ctx, 600, H600, activeQRImage, label, {
                        bg: ['#060612', '#0b1429'], accent: activeQRMode === 'permanent' ? '#00ff66' : '#00f3ff',
                        glow: true, pattern: 'dots', header: '⚡ CYBER VAULT ⚡', icon: '⚡'
                    }); break;
                case 'gamer':
                    canvas.width = 600; canvas.height = H600;
                    drawThemeCard(ctx, 600, H600, activeQRImage, label, {
                        bg: ['#0f0524', '#1d0738', '#081b2e'], accent: '#ff007f',
                        glow: true, pattern: 'stripes', header: '🎮 PLAYER ONE READY', corners: ['🎮','⚡','🕹️','🔥'], icon: '🎮'
                    }); break;
                case 'royal':
                    canvas.width = 600; canvas.height = H600;
                    drawThemeCard(ctx, 600, H600, activeQRImage, label, {
                        bg: ['#0e0b14', '#261b08'], accent: '#ffd700',
                        glow: true, header: '👑 ROYAL VIP VAULT 👑', icon: '👑', pillText: '#ffe57f'
                    }); break;
                case 'floral':
                    canvas.width = 600; canvas.height = H600;
                    drawThemeCard(ctx, 600, H600, activeQRImage, label, {
                        bg: ['#fbc2eb', '#a6c1ee', '#fde2e4'], accent: '#ffffff',
                        corners: ['🌸','✨','✨','🌸'], pillBg: 'rgba(80,35,100,0.85)', icon: '🌸'
                    }); break;
                case 'birthday':
                    canvas.width = 600; canvas.height = H600;
                    drawThemeCard(ctx, 600, H600, activeQRImage, label, {
                        bg: ['#ff512f', '#dd2476', '#8e2de2'], accent: '#ffe57f',
                        pattern: 'dots', header: '🎂 HAPPY SURPRISE! 🎉', corners: ['🎈','🎊','🎁','🎈'], icon: '🎂'
                    }); break;
                case 'galaxy':
                    canvas.width = 600; canvas.height = H600;
                    drawThemeCard(ctx, 600, H600, activeQRImage, label, {
                        bg: ['#04020f', '#1c0f45', '#0a244d'], accent: '#b388ff',
                        glow: true, pattern: 'stars', header: '🚀 COSMIC DROP 🪐', corners: ['✨','🪐','🌟','🚀'], icon: '🚀'
                    }); break;
                case 'beach':
                    canvas.width = 600; canvas.height = H600;
                    drawThemeCard(ctx, 600, H600, activeQRImage, label, {
                        bg: ['#ff7e5f', '#feb47b', '#00b4db'], accent: '#fff59d',
                        pattern: 'waves', header: '🌴 SUMMER VIBES ☀️', corners: ['☀️','🌴','🐚','🌊'], icon: '🌴'
                    }); break;
                case 'butterfly':
                    canvas.width = 600; canvas.height = H600;
                    drawThemeCard(ctx, 600, H600, activeQRImage, label, {
                        bg: ['#1b0a3d', '#5c166e', '#0e4f78'], accent: '#64ffda',
                        glow: true, pattern: 'stars', corners: ['🦋','✨','✨','🦋'], icon: '🦋'
                    }); break;
                case 'fire':
                    canvas.width = 600; canvas.height = H600;
                    drawThemeCard(ctx, 600, H600, activeQRImage, label, {
                        bg: ['#1a0404', '#7a0c0c', '#ff5e00'], accent: '#ffae00',
                        glow: true, pattern: 'stripes', header: '🔥 HOT DROP 🔥', corners: ['🔥','💥','💥','🔥'], icon: '🔥'
                    }); break;
                case 'ice':
                    canvas.width = 600; canvas.height = H600;
                    drawThemeCard(ctx, 600, H600, activeQRImage, label, {
                        bg: ['#0a192f', '#1d5b79', '#88d8f7'], accent: '#e0f7fa',
                        glow: true, pattern: 'dots', header: '❄️ FROST VAULT ❄️', corners: ['❄️','🧊','🧊','❄️'], icon: '❄️'
                    }); break;
                case 'diamond':
                    canvas.width = 600; canvas.height = H600;
                    drawThemeCard(ctx, 600, H600, activeQRImage, label, {
                        bg: ['#0d1117', '#1e2a3a', '#0c2d48'], accent: '#7df9ff',
                        glow: true, pattern: 'stars', header: '💎 DIAMOND EDITION 💎', corners: ['💎','✨','✨','💎'], icon: '💎'
                    }); break;
                case 'festive':
                    canvas.width = 600; canvas.height = H600;
                    drawThemeCard(ctx, 600, H600, activeQRImage, label, {
                        bg: ['#3b0014', '#8f0f2e', '#d97706'], accent: '#ffd700',
                        glow: true, pattern: 'dots', header: '🪔 FESTIVE SPECIAL 🪔', corners: ['🪔','✨','✨','🪔'], icon: '🪔'
                    }); break;
                case 'rainbow':
                    canvas.width = 600; canvas.height = H600;
                    drawThemeCard(ctx, 600, H600, activeQRImage, label, {
                        bg: ['#ff007f', '#ff9900', '#00e676', '#00b0ff', '#9d00ff'], accent: '#ffffff',
                        pattern: 'stripes', header: '🌈 RAINBOW POP 🌈', icon: '🌈'
                    }); break;
                case 'minimal':
                    canvas.width = 600; canvas.height = H600;
                    drawThemeCard(ctx, 600, H600, activeQRImage, label, {
                        bg: ['#101014', '#181820'], accent: '#e4e4e7', borderW: 3,
                        pillBg: '#22222c', icon: ''
                    }); break;
            }
        }

        function drawGiftFrame(ctx, W, H, qrImg, label) {
            const bg = ctx.createLinearGradient(0, 0, W, H);
            bg.addColorStop(0, '#c81d4e'); bg.addColorStop(0.5, '#ff2a6d'); bg.addColorStop(1, '#7b1fa2');
            ctx.fillStyle = bg; ctx.fillRect(0, 0, W, H);
            ctx.strokeStyle = 'rgba(255,255,255,0.10)'; ctx.lineWidth = 18;
            for (let i = -H; i < W + H; i += 55) { ctx.beginPath(); ctx.moveTo(i, 0); ctx.lineTo(i + H, H); ctx.stroke(); }

            const ribV = ctx.createLinearGradient(W/2 - 34, 0, W/2 + 34, 0);
            ribV.addColorStop(0, '#b8860b'); ribV.addColorStop(0.5, '#ffe57f'); ribV.addColorStop(1, '#b8860b');
            ctx.fillStyle = ribV; ctx.fillRect(W/2 - 34, 0, 68, H);
            ctx.fillRect(0, 312, W, 60);

            ctx.save(); ctx.translate(W/2, 92);
            ctx.fillStyle = '#ffd54f'; ctx.strokeStyle = '#ffab00'; ctx.lineWidth = 5;
            ctx.beginPath(); ctx.moveTo(0,0); ctx.bezierCurveTo(-125,-85,-140,52,0,14); ctx.fill(); ctx.stroke();
            ctx.beginPath(); ctx.moveTo(0,0); ctx.bezierCurveTo(125,-85,140,52,0,14); ctx.fill(); ctx.stroke();
            drawRoundRect(ctx, -25, -18, 50, 44, 14); ctx.fillStyle = '#ffca28'; ctx.fill(); ctx.stroke();
            ctx.restore();

            ctx.save(); ctx.shadowColor = 'rgba(0,0,0,0.45)'; ctx.shadowBlur = 26;
            drawRoundRect(ctx, 115, 160, 370, 370, 26); ctx.fillStyle = '#fff'; ctx.fill(); ctx.restore();
            ctx.lineWidth = 6; ctx.strokeStyle = '#ffd700';
            drawRoundRect(ctx, 115, 160, 370, 370, 26); ctx.stroke();
            drawQRWithLogo(ctx, qrImg, 138, 183, 324);

            if (label) {
                drawRoundRect(ctx, 85, 565, 430, 82, 18);
                ctx.fillStyle = 'rgba(15,10,25,0.9)'; ctx.fill();
                ctx.lineWidth = 3; ctx.strokeStyle = '#ffd700'; ctx.stroke();
                ctx.fillStyle = '#fff'; ctx.font = '900 28px Segoe UI'; ctx.textAlign = 'center';
                ctx.fillText('🎁 ' + label, W/2, 616);
            }
        }

        function drawToffeeFrame(ctx, W, H, qrImg, label) {
            const bg = ctx.createRadialGradient(W/2, H/2, 60, W/2, H/2, 450);
            bg.addColorStop(0, '#1e0b36'); bg.addColorStop(1, '#07040e');
            ctx.fillStyle = bg; ctx.fillRect(0, 0, W, H);
            const candyGrad = ctx.createLinearGradient(0, 60, 0, H - 60);
            candyGrad.addColorStop(0, '#ff007f'); candyGrad.addColorStop(0.5, '#ff8a00'); candyGrad.addColorStop(1, '#ff007f');
            [[155,35,55,25],[W-155,W-35,W-55,W-25]].forEach(([x0,x1,x2,x3]) => {
                ctx.beginPath(); ctx.moveTo(x0,185); ctx.lineTo(x1,90); ctx.lineTo(x2,140); ctx.lineTo(x3,185);
                ctx.lineTo(x2,230); ctx.lineTo(x3,275); ctx.lineTo(x2,325); ctx.lineTo(x1,370); ctx.lineTo(x0,275);
                ctx.closePath(); ctx.fillStyle = candyGrad; ctx.fill(); ctx.lineWidth = 4; ctx.strokeStyle = '#ffd700'; ctx.stroke();
            });
            drawRoundRect(ctx, 145, 45, W - 290, H - 90, 72);
            const bGrad = ctx.createLinearGradient(145, 45, W - 145, H - 45);
            bGrad.addColorStop(0, '#ff1e8e'); bGrad.addColorStop(0.5, '#ff7b00'); bGrad.addColorStop(1, '#9d00ff');
            ctx.fillStyle = bGrad; ctx.fill();
            ctx.lineWidth = 6; ctx.strokeStyle = '#ffd700'; ctx.stroke();
            const qrY = label ? 68 : 96, qrS = label ? 256 : 268;
            drawRoundRect(ctx, (W - qrS)/2, qrY, qrS, qrS, 22); ctx.fillStyle = '#fff'; ctx.fill();
            drawQRWithLogo(ctx, qrImg, (W - qrS)/2 + 16, qrY + 16, qrS - 32);
            if (label) {
                drawRoundRect(ctx, 200, 342, 360, 48, 24); ctx.fillStyle = 'rgba(10,5,20,0.86)'; ctx.fill();
                ctx.fillStyle = '#fff'; ctx.font = '900 22px Segoe UI'; ctx.textAlign = 'center';
                ctx.fillText('🍬 ' + label, W/2, 374);
            }
        }

        function drawChocolateFrame(ctx, W, H, qrImg, label) {
            ctx.fillStyle = '#2d140a'; ctx.fillRect(0, 0, W, H);
            const cols = 4, rows = 5, cw = W / cols, ch = H / rows;
            for (let r = 0; r < rows; r++) {
                for (let c = 0; c < cols; c++) {
                    const x = c * cw + 6, y = r * ch + 6, w = cw - 12, h = ch - 12;
                    ctx.fillStyle = '#4e2312'; drawRoundRect(ctx, x, y, w, h, 10); ctx.fill();
                    ctx.fillStyle = '#6b321b'; drawRoundRect(ctx, x + 10, y + 10, w - 20, h - 20, 6); ctx.fill();
                    ctx.strokeStyle = '#36160a'; ctx.lineWidth = 3; drawRoundRect(ctx, x + 10, y + 10, w - 20, h - 20, 6); ctx.stroke();
                }
            }
            const gold = ctx.createLinearGradient(0, 0, W, 0);
            gold.addColorStop(0, '#b8860b'); gold.addColorStop(0.5, '#fff0a6'); gold.addColorStop(1, '#b8860b');
            ctx.beginPath(); ctx.moveTo(0, 0); ctx.lineTo(W, 0); ctx.lineTo(W, 95);
            for (let x = W; x >= 0; x -= 40) ctx.lineTo(x, (x % 80 === 0) ? 75 : 102);
            ctx.closePath(); ctx.fillStyle = gold; ctx.fill();

            const wrapGrad = ctx.createLinearGradient(0, 120, W, 560);
            wrapGrad.addColorStop(0, '#4a148c'); wrapGrad.addColorStop(0.5, '#7b1fa2'); wrapGrad.addColorStop(1, '#311b92');
            ctx.save(); ctx.shadowColor = 'rgba(0,0,0,0.6)'; ctx.shadowBlur = 24;
            drawRoundRect(ctx, 52, 118, W - 104, label ? 535 : 445, 26);
            ctx.fillStyle = wrapGrad; ctx.fill(); ctx.restore();
            ctx.lineWidth = 5; ctx.strokeStyle = gold; ctx.stroke();

            ctx.fillStyle = '#ffe57f'; ctx.font = 'italic 900 26px Georgia, serif'; ctx.textAlign = 'center';
            ctx.fillText('🍫 SWEET SURPRISE 🍫', W/2, 160);

            drawRoundRect(ctx, 115, 180, 370, 370, 22); ctx.fillStyle = '#fff'; ctx.fill();
            drawQRWithLogo(ctx, qrImg, 137, 202, 326);
            if (label) { ctx.fillStyle = '#ffffff'; ctx.font = '900 28px Segoe UI'; ctx.fillText(label, W/2, 612); }
        }

        function drawCoffeeFrame(ctx, W, H, qrImg, label) {
            const bg = ctx.createLinearGradient(0, 0, W, H);
            bg.addColorStop(0, '#1e130c'); bg.addColorStop(1, '#4a2c1d');
            ctx.fillStyle = bg; ctx.fillRect(0, 0, W, H);
            ctx.strokeStyle = 'rgba(255, 235, 205, 0.45)'; ctx.lineWidth = 7; ctx.lineCap = 'round';
            [230, 300, 370].forEach((sx, idx) => {
                ctx.beginPath(); ctx.moveTo(sx, 115);
                ctx.bezierCurveTo(sx - 24, 85, sx + 24, 55, sx, 25 + idx * 6); ctx.stroke();
            });
            drawRoundRect(ctx, 90, 125, 420, 44, 18); ctx.fillStyle = '#f5ebe0'; ctx.fill();
            drawRoundRect(ctx, 115, 106, 370, 26, 10); ctx.fillStyle = '#e3d5ca'; ctx.fill();
            ctx.beginPath(); ctx.moveTo(110, 169); ctx.lineTo(490, 169); ctx.lineTo(445, 650); ctx.lineTo(155, 650);
            ctx.closePath(); ctx.fillStyle = '#f5ebe0'; ctx.fill();
            ctx.beginPath(); ctx.moveTo(118, 220); ctx.lineTo(482, 220); ctx.lineTo(454, 580); ctx.lineTo(146, 580);
            ctx.closePath();
            const sleeve = ctx.createLinearGradient(118, 220, 482, 580);
            sleeve.addColorStop(0, '#b07d52'); sleeve.addColorStop(0.5, '#c89b6e'); sleeve.addColorStop(1, '#8c5a32');
            ctx.fillStyle = sleeve; ctx.fill(); ctx.lineWidth = 4; ctx.strokeStyle = '#5c3a21'; ctx.stroke();
            drawRoundRect(ctx, 168, 245, 264, 264, 18); ctx.fillStyle = '#fff'; ctx.fill();
            drawQRWithLogo(ctx, qrImg, 182, 259, 236);
            ctx.fillStyle = '#2d140a'; ctx.font = '900 24px Georgia, serif'; ctx.textAlign = 'center';
            ctx.fillText(label ? '☕ ' + label : '☕ SCAN & SIP', W/2, 552);
        }

        function drawLoveFrame(ctx, W, H, qrImg, label) {
            const bg = ctx.createLinearGradient(0, 0, W, H);
            bg.addColorStop(0, '#ff758c'); bg.addColorStop(1, '#ff7eb3');
            ctx.fillStyle = bg; ctx.fillRect(0, 0, W, H);
            drawRoundRect(ctx, 48, 85, W - 96, H - 130, 26); ctx.fillStyle = '#fff5f7'; ctx.fill();
            ctx.beginPath(); ctx.moveTo(52, 95); ctx.lineTo(W/2, 230); ctx.lineTo(W - 52, 95); ctx.closePath();
            ctx.fillStyle = '#ffd1dc'; ctx.fill();
            ctx.beginPath(); ctx.arc(W/2, 108, 34, 0, Math.PI * 2); ctx.fillStyle = '#e6194b'; ctx.fill();
            ctx.font = '32px Segoe UI'; ctx.textAlign = 'center'; ctx.fillText('💌', W/2, 119);
            drawRoundRect(ctx, 115, 166, 370, 370, 22); ctx.fillStyle = '#fff'; ctx.fill();
            ctx.lineWidth = 4; ctx.strokeStyle = '#ff4d79'; ctx.stroke();
            drawQRWithLogo(ctx, qrImg, 138, 189, 324);
            if (label) { ctx.fillStyle = '#b80f3e'; ctx.font = 'italic 900 29px Georgia, serif'; ctx.fillText('❤️ ' + label + ' ❤️', W/2, 600); }
        }

        function drawTicketFrame(ctx, W, H, qrImg, label) {
            ctx.fillStyle = '#090914'; ctx.fillRect(0, 0, W, H);
            const tGrad = ctx.createLinearGradient(35, 40, W - 35, H - 40);
            tGrad.addColorStop(0, '#ff9a00'); tGrad.addColorStop(0.5, '#ff2e63'); tGrad.addColorStop(1, '#6a00ff');
            drawRoundRect(ctx, 36, 40, W - 72, H - 80, 24); ctx.fillStyle = tGrad; ctx.fill();
            ctx.fillStyle = '#090914';
            ctx.beginPath(); ctx.arc(36, H/2, 26, 0, Math.PI*2); ctx.fill();
            ctx.beginPath(); ctx.arc(W - 36, H/2, 26, 0, Math.PI*2); ctx.fill();
            ctx.save(); ctx.setLineDash([12, 10]); ctx.strokeStyle = 'rgba(255,255,255,0.65)'; ctx.lineWidth = 4;
            ctx.beginPath(); ctx.moveTo(275, 58); ctx.lineTo(275, H - 58); ctx.stroke(); ctx.restore();
            ctx.fillStyle = '#fff'; ctx.textAlign = 'center'; ctx.font = '900 34px Segoe UI'; ctx.fillText('VIP PASS', 158, 155);
            ctx.fillStyle = '#ffe57f'; ctx.font = 'bold 20px Segoe UI'; ctx.fillText('★ ADMIT ONE ★', 158, 195);
            ctx.fillStyle = '#fff'; ctx.font = '900 22px Segoe UI'; ctx.fillText(label ? label.slice(0, 14) : 'SCAN TO ENTER', 158, 285);
            drawRoundRect(ctx, 325, 76, 288, 288, 20); ctx.fillStyle = '#fff'; ctx.fill();
            drawQRWithLogo(ctx, qrImg, 343, 94, 252);
        }

        function drawPhoneFrame(ctx, W, H, qrImg, label) {
            const bg = ctx.createLinearGradient(0, 0, W, H);
            bg.addColorStop(0, '#0f2027'); bg.addColorStop(1, '#2c5364');
            ctx.fillStyle = bg; ctx.fillRect(0, 0, W, H);
            drawRoundRect(ctx, 56, 32, W - 112, H - 64, 54); ctx.fillStyle = '#181822'; ctx.fill();
            ctx.lineWidth = 5; ctx.strokeStyle = '#4c5468'; ctx.stroke();
            drawRoundRect(ctx, 74, 50, W - 148, H - 100, 40); ctx.fillStyle = '#14142b'; ctx.fill();
            drawRoundRect(ctx, W/2 - 58, 66, 116, 26, 13); ctx.fillStyle = '#000'; ctx.fill();
            drawRoundRect(ctx, 102, 135, 316, 316, 24); ctx.fillStyle = '#fff'; ctx.fill();
            drawQRWithLogo(ctx, qrImg, 118, 151, 284);
            ctx.textAlign = 'center'; ctx.fillStyle = '#00f3ff'; ctx.font = 'bold 24px Segoe UI';
            ctx.fillText(label || 'SCAN WITH CAMERA', W/2, 535);
            drawRoundRect(ctx, W/2 - 65, H - 72, 130, 8, 4); ctx.fillStyle = 'rgba(255,255,255,0.45)'; ctx.fill();
        }

        function drawPolaroidFrame(ctx, W, H, qrImg, label) {
            const bg = ctx.createLinearGradient(0, 0, W, H);
            bg.addColorStop(0, '#141e30'); bg.addColorStop(1, '#243b55');
            ctx.fillStyle = bg; ctx.fillRect(0, 0, W, H);
            drawRoundRect(ctx, 55, 45, 490, 610, 14); ctx.fillStyle = '#fafafa'; ctx.fill();
            ctx.fillStyle = '#111'; ctx.fillRect(85, 75, 430, 430);
            ctx.fillStyle = '#fff'; ctx.fillRect(92, 82, 416, 416);
            drawQRWithLogo(ctx, qrImg, 110, 100, 380);
            ctx.fillStyle = '#1a1a2e'; ctx.font = 'italic bold 32px Georgia, serif'; ctx.textAlign = 'center';
            ctx.fillText(label || '📸 Scan Me', W/2, 590);
        }

        function drawVinylFrame(ctx, W, H, qrImg, label) {
            ctx.fillStyle = '#0b0a12'; ctx.fillRect(0, 0, W, H);
            const cx = W/2, cy = 310;
            ctx.beginPath(); ctx.arc(cx, cy, 275, 0, Math.PI*2); ctx.fillStyle = '#141418'; ctx.fill();
            ctx.strokeStyle = 'rgba(255,255,255,0.08)'; ctx.lineWidth = 2;
            for (let r = 210; r <= 265; r += 11) { ctx.beginPath(); ctx.arc(cx, cy, r, 0, Math.PI*2); ctx.stroke(); }
            const lblGrad = ctx.createLinearGradient(cx-190, cy-190, cx+190, cy+190);
            lblGrad.addColorStop(0, '#ff007f'); lblGrad.addColorStop(1, '#00f3ff');
            ctx.beginPath(); ctx.arc(cx, cy, 198, 0, Math.PI*2); ctx.fillStyle = lblGrad; ctx.fill();
            drawRoundRect(ctx, cx - 145, cy - 145, 290, 290, 24); ctx.fillStyle = '#fff'; ctx.fill();
            drawQRWithLogo(ctx, qrImg, cx - 130, cy - 130, 260);
            if (label) { ctx.fillStyle = '#00f3ff'; ctx.font = '900 26px Segoe UI'; ctx.textAlign = 'center'; ctx.fillText('💿 ' + label, W/2, H - 30); }
        }

        function drawFilmFrame(ctx, W, H, qrImg, label) {
            ctx.fillStyle = '#111115'; ctx.fillRect(0, 0, W, H);
            ctx.fillStyle = '#f59e0b';
            for (let x = 22; x < W - 20; x += 52) {
                drawRoundRect(ctx, x, 20, 32, 42, 6); ctx.fill();
                drawRoundRect(ctx, x, H - 62, 32, 42, 6); ctx.fill();
            }
            drawRoundRect(ctx, 110, 102, 380, 380, 16); ctx.fillStyle = '#fff'; ctx.fill();
            drawQRWithLogo(ctx, qrImg, 132, 124, 336);
            if (label) { ctx.fillStyle = '#f59e0b'; ctx.font = '900 28px Segoe UI'; ctx.textAlign = 'center'; ctx.fillText('🎞️ ' + label, W/2, H - 96); }
        }

        function drawCreditCardFrame(ctx, W, H, qrImg, label) {
            ctx.fillStyle = '#07070c'; ctx.fillRect(0, 0, W, H);
            const cGrad = ctx.createLinearGradient(30, 30, W - 30, H - 30);
            cGrad.addColorStop(0, '#1f2937'); cGrad.addColorStop(0.5, '#111827'); cGrad.addColorStop(1, '#374151');
            drawRoundRect(ctx, 32, 32, W - 64, H - 64, 28); ctx.fillStyle = cGrad; ctx.fill();
            ctx.lineWidth = 4; ctx.strokeStyle = '#ffd700'; ctx.stroke();
            drawRoundRect(ctx, 78, 120, 84, 62, 10); ctx.fillStyle = '#ffd700'; ctx.fill();
            ctx.strokeStyle = '#9a6b00'; ctx.lineWidth = 2; ctx.stroke();
            ctx.fillStyle = '#ffd700'; ctx.font = 'bold 26px Segoe UI'; ctx.textAlign = 'left';
            ctx.fillText('VAULT BLACK', 78, 86);
            ctx.fillStyle = '#e5e7eb'; ctx.font = 'bold 22px monospace';
            ctx.fillText('•••• •••• •••• 2026', 78, 255);
            ctx.fillStyle = '#9ca3af'; ctx.font = 'bold 22px Segoe UI';
            ctx.fillText((label || 'PREMIUM ACCESS').toUpperCase().slice(0, 18), 78, 365);
            drawRoundRect(ctx, 405, 86, 268, 268, 18); ctx.fillStyle = '#fff'; ctx.fill();
            drawQRWithLogo(ctx, qrImg, 421, 102, 236);
        }

        function drawMusicPlayerFrame(ctx, W, H, qrImg, label) {
            const bg = ctx.createLinearGradient(0, 0, 0, H);
            bg.addColorStop(0, '#1db954'); bg.addColorStop(0.5, '#121212'); bg.addColorStop(1, '#090909');
            ctx.fillStyle = bg; ctx.fillRect(0, 0, W, H);
            ctx.fillStyle = '#fff'; ctx.font = 'bold 18px Segoe UI'; ctx.textAlign = 'center';
            ctx.fillText('NOW PLAYING • SCAN QR', W/2, 56);
            drawRoundRect(ctx, 105, 88, 370, 370, 22); ctx.fillStyle = '#fff'; ctx.fill();
            drawQRWithLogo(ctx, qrImg, 127, 110, 326);
            ctx.fillStyle = '#fff'; ctx.font = '900 28px Segoe UI'; ctx.textAlign = 'left';
            ctx.fillText(label || 'Neon Vault Mix', 76, 520);
            ctx.fillStyle = '#1db954'; ctx.font = 'bold 18px Segoe UI'; ctx.fillText('Tap Camera to Open', 76, 550);
            drawRoundRect(ctx, 76, 580, W - 152, 8, 4); ctx.fillStyle = '#333'; ctx.fill();
            drawRoundRect(ctx, 76, 580, 260, 8, 4); ctx.fillStyle = '#1db954'; ctx.fill();
            ctx.fillStyle = '#fff'; ctx.font = '36px Segoe UI'; ctx.textAlign = 'center';
            ctx.fillText('⏮   ⏯   ⏭', W/2, 650);
        }

        function drawIdBadgeFrame(ctx, W, H, qrImg, label) {
            ctx.fillStyle = '#0d1117'; ctx.fillRect(0, 0, W, H);
            drawRoundRect(ctx, 48, 65, W - 96, H - 100, 26); ctx.fillStyle = '#f8fafc'; ctx.fill();
            drawRoundRect(ctx, 48, 65, W - 96, 120, 26); ctx.fillStyle = '#0284c7'; ctx.fill();
            ctx.fillRect(48, 130, W - 96, 55);
            drawRoundRect(ctx, W/2 - 55, 88, 110, 18, 9); ctx.fillStyle = '#0d1117'; ctx.fill();
            ctx.fillStyle = '#fff'; ctx.font = '900 26px Segoe UI'; ctx.textAlign = 'center';
            ctx.fillText('OFFICIAL ACCESS PASS', W/2, 155);
            drawRoundRect(ctx, 110, 215, 340, 340, 18); ctx.fillStyle = '#fff'; ctx.fill();
            ctx.lineWidth = 3; ctx.strokeStyle = '#cbd5e1'; ctx.stroke();
            drawQRWithLogo(ctx, qrImg, 128, 233, 304);
            ctx.fillStyle = '#0f172a'; ctx.font = '900 26px Segoe UI';
            ctx.fillText(label || 'VERIFIED MEMBER', W/2, 616);
        }

        function drawNotebookFrame(ctx, W, H, qrImg, label) {
            ctx.fillStyle = '#fefce8'; ctx.fillRect(0, 0, W, H);
            ctx.strokeStyle = 'rgba(59, 130, 246, 0.25)'; ctx.lineWidth = 2;
            for (let y = 60; y < H; y += 36) { ctx.beginPath(); ctx.moveTo(0, y); ctx.lineTo(W, y); ctx.stroke(); }
            ctx.strokeStyle = 'rgba(239, 68, 68, 0.55)'; ctx.lineWidth = 3;
            ctx.beginPath(); ctx.moveTo(78, 0); ctx.lineTo(78, H); ctx.stroke();
            for (let y = 45; y < H - 30; y += 52) {
                ctx.beginPath(); ctx.arc(36, y, 12, 0, Math.PI*2); ctx.fillStyle = '#334155'; ctx.fill();
            }
            drawRoundRect(ctx, 125, 108, 370, 370, 18); ctx.fillStyle = '#fff'; ctx.fill();
            ctx.lineWidth = 4; ctx.strokeStyle = '#1e293b'; ctx.stroke();
            drawQRWithLogo(ctx, qrImg, 147, 130, 326);
            if (label) { ctx.fillStyle = '#1e293b'; ctx.font = 'italic 900 30px Georgia, serif'; ctx.textAlign = 'center'; ctx.fillText('📓 ' + label, W/2 + 20, 565); }
        }

        function drawStampFrame(ctx, W, H, qrImg, label) {
            ctx.fillStyle = '#1c1917'; ctx.fillRect(0, 0, W, H);
            ctx.fillStyle = '#faf3e0'; ctx.fillRect(34, 34, W - 68, H - 68);
            ctx.fillStyle = '#1c1917';
            for (let x = 34; x <= W - 34; x += 32) {
                ctx.beginPath(); ctx.arc(x, 34, 10, 0, Math.PI*2); ctx.fill();
                ctx.beginPath(); ctx.arc(x, H - 34, 10, 0, Math.PI*2); ctx.fill();
            }
            for (let y = 34; y <= H - 34; y += 32) {
                ctx.beginPath(); ctx.arc(34, y, 10, 0, Math.PI*2); ctx.fill();
                ctx.beginPath(); ctx.arc(W - 34, y, 10, 0, Math.PI*2); ctx.fill();
            }
            ctx.strokeStyle = '#b91c1c'; ctx.lineWidth = 4; ctx.strokeRect(62, 62, W - 124, H - 124);
            ctx.fillStyle = '#b91c1c'; ctx.font = 'bold 20px Georgia, serif'; ctx.textAlign = 'center';
            ctx.fillText('POSTAGE PAID • AIR MAIL', W/2, 98);
            drawRoundRect(ctx, 120, 118, 360, 360, 10); ctx.fillStyle = '#fff'; ctx.fill();
            drawQRWithLogo(ctx, qrImg, 138, 136, 324);
            if (label) { ctx.fillStyle = '#292524'; ctx.font = 'bold 28px Georgia, serif'; ctx.fillText(label, W/2, H - 92); }
        }

        function drawPizzaBoxFrame(ctx, W, H, qrImg, label) {
            const sq = 40;
            for (let y = 0; y < H; y += sq) {
                for (let x = 0; x < W; x += sq) {
                    ctx.fillStyle = ((x/sq + y/sq) % 2 === 0) ? '#d90429' : '#fff8f0';
                    ctx.fillRect(x, y, sq, sq);
                }
            }
            drawRoundRect(ctx, 56, 56, W - 112, H - 112, 24);
            ctx.fillStyle = '#fff3e0'; ctx.fill();
            ctx.lineWidth = 6; ctx.strokeStyle = '#d90429'; ctx.stroke();
            ctx.fillStyle = '#d90429'; ctx.font = '900 28px Georgia, serif'; ctx.textAlign = 'center';
            ctx.fillText('🍕 FRESH & HOT SCAN! 🍕', W/2, 106);
            drawRoundRect(ctx, 120, 125, 360, 360, 18); ctx.fillStyle = '#fff'; ctx.fill();
            drawQRWithLogo(ctx, qrImg, 138, 143, 324);
            if (label) { ctx.fillStyle = '#9b2226'; ctx.font = '900 28px Segoe UI'; ctx.fillText(label, W/2, H - 95); }
        }

        function downloadStyledQR() {
            const a = document.createElement('a');
            a.href = document.getElementById('styled-qr-canvas').toDataURL('image/png');
            a.download = `Vault_${activeQRFrame}_QR.png`;
            a.click();
        }

        async function shareStyledQR() {
            document.getElementById('styled-qr-canvas').toBlob(async blob => {
                try {
                    const file = new File([blob], `Vault_${activeQRFrame}_QR.png`, { type: 'image/png' });
                    if (navigator.canShare && navigator.canShare({ files: [file] })) await navigator.share({ title: 'Styled QR', files: [file] });
                    else if (navigator.share) await navigator.share({ title: 'Styled QR', url: activeQRUrl });
                    else copyCurrentVaultLink();
                } catch (err) {}
            }, 'image/png');
        }

        function copyCurrentVaultLink() {
            if (activeQRUrl) navigator.clipboard.writeText(activeQRUrl).then(() => alert("Link Copied! 📋"));
        }

        function downloadQR(imgId, typeName) {
            const a = document.createElement('a'); a.href = document.getElementById(imgId).src;
            a.download = `Vault_${typeName}_QR.png`; a.click();
        }
        async function shareQR(imgId) {
            try {
                const res = await fetch(document.getElementById(imgId).src);
                const file = new File([await res.blob()], "Vault_QR.png", { type: "image/png" });
                if (navigator.share) await navigator.share({ title: 'Vault QR', files: [file] });
                else copyReceiveLink();
            } catch (err) {}
        }
        window.fetchReceivedFiles = function() {
            fetch('/api/list_received').then(r => r.json()).then(data => {
                const list = document.getElementById('file-list');
                if (!data.files.length) { list.innerHTML = '<p style="color:#555; text-align:center;">Listening for files...</p>'; return; }
                list.innerHTML = '';
                data.files.forEach(f => {
                    const url = `/get_file/${encodeURIComponent(f)}`;
                    list.innerHTML += `
                    <div class="file-list-item" style="border-left-color:var(--cyan);">
                        <div style="font-weight:bold; color:#fff; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; width:55%;" title="${escapeHtml(f)}">${escapeHtml(f)}</div>
                        <div style="display:flex; gap:5px;">
                            <button class="btn-action btn-view" onclick="window.open('${url}', '_blank')">VIEW</button>
                            <a href="${url}" download class="btn-action btn-down" style="background:var(--cyan);">SAVE</a>
                        </div>
                    </div>`;
                });
            });
        };
        socket.on('refresh_uploads', () => fetchReceivedFiles());
        socket.on('update_radar', data => {
            const list = document.getElementById('device-list');
            list.innerHTML = data.devices.length ? '' : '<li>Scanning network...</li>';
            data.devices.forEach(d => list.innerHTML += `<li style="margin-bottom:8px; font-weight:bold; text-shadow:0 0 10px var(--purple);">🟢 ${escapeHtml(d)}</li>`);
        });
    </script>

    {% elif mode == 'phone_auth' %}
    <!-- ================= PHONE LOGIN / PIN PAGE (MASKED PIN INPUT + EYE TOGGLE) ================= -->
    <style>
        .phone-container { width: 100%; max-width: 420px; margin: 20px auto; position: relative; z-index:2; }
        .phone-pin-wrap { position: relative; display: inline-block; margin: 20px 0; }
        .pin-input {
            font-size: 2rem; width: 215px; text-align: center; letter-spacing: 8px;
            background: #111; color: var(--cyan); border: 2px solid var(--cyan);
            border-radius: 10px; padding: 10px 44px 10px 16px; outline: none;
        }
        .phone-eye-btn {
            position: absolute; right: 10px; top: 50%; transform: translateY(-50%);
            background: transparent; border: none; font-size: 1.3rem; cursor: pointer; color: #fff;
        }
        .swipe-container { width: 100%; background: #1b1b2c; border-radius: 50px; height: 60px; position: relative; margin-top: 18px; border: 2px solid var(--cyan); display: none; touch-action: none; }
        .swipe-slider { width: 58px; height: 56px; background: linear-gradient(45deg, var(--cyan), var(--purple)); border-radius: 50px; position: absolute; left: 0; top: 0; display: flex; align-items: center; justify-content: center; cursor: pointer; z-index: 2; font-size: 1.5rem; user-select: none; }
        .swipe-text { position: absolute; width: 100%; line-height: 56px; color: #fff; font-weight: bold; z-index: 1; pointer-events: none; text-align: center; }
    </style>
    <div style="text-align:center; width:100%;">
        <div id="step-1" class="phone-container box box-cyan">
            <h1 style="color:var(--cyan);">CYBER VAULT</h1>
            <p style="color:#aaa; font-size:0.9rem; margin-top:10px;">Tap 👁️ on Laptop to peek PIN & enter below</p>
            <div class="phone-pin-wrap">
                <input type="password" inputmode="numeric" maxlength="4" pattern="[0-9]*" id="pin-input" class="pin-input" placeholder="••••" autocomplete="off" oninput="this.value=this.value.replace(/[^0-9]/g,'')" onkeydown="if(event.key==='Enter') verifyPin()">
                <button type="button" class="phone-eye-btn" id="phone-eye-btn" onclick="togglePhonePin()">👁️</button>
            </div>
            <p id="pin-error-msg" style="color:#ff4d6d; font-size:0.85rem; font-weight:bold; margin-bottom:10px; min-height:18px;"></p>
            <button class="btn" onclick="verifyPin()">UNLOCK SYSTEM</button>
        </div>

        <div id="step-2" style="display:none; padding-bottom:50px; width:100%;">
            {% if phone_action == 'receive' %}
            <div class="phone-container box box-pink">
                <h2 style="color:var(--pink)">📤 SEND TO LAPTOP</h2>
                <input type="file" id="file-input" multiple style="display:none;" onchange="filesSelected()">
                <div id="upload-ui">
                    <div style="background:rgba(0,0,0,0.5); padding:30px; border-radius:12px; border:2px dashed var(--pink); cursor:pointer;" onclick="document.getElementById('file-input').click()">
                        <h1 style="font-size:3rem; margin:0;">📁</h1>
                        <p style="color:#aaa; margin-top:10px;">Tap to select files</p>
                    </div>
                    <h4 id="selection-text" style="color:var(--cyan); margin-top:15px;"></h4>
                    <div class="swipe-container" id="swipe-box">
                        <div class="swipe-text" id="swipe-text">SWIPE TO SEND >>></div>
                        <div class="swipe-slider" id="slider">🚀</div>
                    </div>
                    <button id="tap-send-btn" class="btn" style="display:none; margin-top:12px; background:linear-gradient(45deg, var(--cyan), var(--purple));" onclick="triggerUploadNow()">🚀 TAP TO SEND NOW</button>
                </div>
                <div id="progress-container" class="progress-circle" style="display:none;">
                    <div class="progress-circle-inner" id="progress-text">0%</div>
                </div>
            </div>
            {% endif %}

            {% if phone_action == 'share' %}
            <div class="phone-container box box-orange">
                <h2 style="color:var(--orange)">📥 RECEIVED DROP</h2>
                <button class="btn" style="background:var(--cyan); color:#000; margin-bottom:15px; width:auto; padding:6px 15px;" onclick="fetchSharedFiles()">🔄 REFRESH</button>
                <div id="download-list" style="text-align:left;"><p style="color:#555; text-align:center;">Empty...</p></div>
            </div>
            {% endif %}
        </div>
    </div>

    <script>
        const socket = io();
        const actionType = "{{ phone_action }}";
        function escapeHtml(str) { return String(str).replace(/[&<>"']/g, m => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m])); }

        function togglePhonePin() {
            const inp = document.getElementById('pin-input');
            const btn = document.getElementById('phone-eye-btn');
            if (inp.type === 'password') { inp.type = 'text'; btn.innerText = '🙈'; }
            else { inp.type = 'password'; btn.innerText = '👁️'; }
        }

        function verifyPin() {
            const errEl = document.getElementById('pin-error-msg');
            errEl.innerText = '';
            fetch('/api/verify_pin', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({pin: document.getElementById('pin-input').value, action: actionType})
            })
            .then(r => r.json()).then(d => {
                if (d.status === 'success') {
                    document.getElementById('step-1').style.display = 'none';
                    document.getElementById('step-2').style.display = 'block';
                    if (actionType === 'share') fetchSharedFiles();
                } else {
                    errEl.innerText = d.msg || "INCORRECT PIN OR EXPIRED.";
                    document.getElementById('pin-input').value = '';
                }
            });
        }

        if (actionType === 'receive') {
            let slider = document.getElementById('slider'), swipeBox = document.getElementById('swipe-box'), tapBtn = document.getElementById('tap-send-btn');
            let isDragging = false, startX = 0;

            window.filesSelected = function() {
                let files = document.getElementById('file-input').files;
                if (files.length) {
                    document.getElementById('selection-text').innerText = `${files.length} File(s) Selected`;
                    swipeBox.style.display = 'block';
                    tapBtn.style.display = 'block';
                    slider.style.left = '0px';
                }
            };

            slider.addEventListener('touchstart', e => { isDragging = true; startX = e.touches[0].clientX; }, { passive: false });
            slider.addEventListener('touchmove', e => {
                if (!isDragging) return;
                e.preventDefault();
                let move = e.touches[0].clientX - startX, maxMove = swipeBox.clientWidth - slider.clientWidth - 4;
                if (move > 0 && move <= maxMove) slider.style.left = move + 'px';
                if (move >= maxMove - 12) { isDragging = false; triggerUploadNow(); }
            }, { passive: false });
            slider.addEventListener('touchend', () => { if (isDragging) { slider.style.left = '0px'; isDragging = false; } });

            window.triggerUploadNow = function() {
                if (!document.getElementById('file-input').files.length) return;
                document.getElementById('upload-ui').style.display = 'none';
                document.getElementById('progress-container').style.display = 'flex';
                let fd = new FormData(), files = document.getElementById('file-input').files;
                for (let f of files) fd.append('files', f);
                let xhr = new XMLHttpRequest(); xhr.open('POST', '/api/upload', true);
                xhr.upload.onprogress = e => {
                    if (e.lengthComputable) {
                        let p = Math.round((e.loaded / e.total) * 100);
                        document.getElementById('progress-text').innerText = p + "%";
                        document.getElementById('progress-container').style.background = `conic-gradient(var(--cyan) ${p}%, #222 ${p}%)`;
                    }
                };
                xhr.onload = () => {
                    alert(xhr.status === 200 ? "Files Sent Successfully! 🚀" : "Upload Failed");
                    document.getElementById('progress-container').style.display = 'none';
                    document.getElementById('progress-text').innerText = "0%";
                    document.getElementById('upload-ui').style.display = 'block';
                    document.getElementById('file-input').value = "";
                    document.getElementById('selection-text').innerText = "";
                    swipeBox.style.display = 'none';
                    tapBtn.style.display = 'none';
                    socket.emit('notify_upload');
                };
                xhr.onerror = () => {
                    alert("Network Error!");
                    document.getElementById('progress-container').style.display = 'none';
                    document.getElementById('upload-ui').style.display = 'block';
                };
                xhr.send(fd);
            };
        }
        window.fetchSharedFiles = function() {
            fetch('/api/list_shared').then(r => r.json()).then(data => {
                let list = document.getElementById('download-list');
                if (!data.files?.length && !data.links?.length) { list.innerHTML = '<p style="color:#555; text-align:center;">Empty or expired...</p>'; return; }
                list.innerHTML = '';
                (data.links || []).forEach(link => {
                    list.innerHTML += `<div class="file-list-item" style="border-left-color:var(--cyan);"><div style="font-weight:bold; color:var(--cyan); white-space:nowrap; overflow:hidden; text-overflow:ellipsis; width:62%;">${escapeHtml(link)}</div><a href="${escapeHtml(link)}" target="_blank" class="btn-action btn-view">OPEN 🔗</a></div>`;
                });
                (data.files || []).forEach(f => {
                    let url = `/get_file/${encodeURIComponent(f)}`;
                    list.innerHTML += `<div class="file-list-item" style="border-left-color:var(--orange);"><div style="font-weight:bold; color:#fff; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; width:52%;">${escapeHtml(f)}</div><div style="display:flex; gap:5px;"><button class="btn-action btn-view" onclick="window.open('${url}','_blank')">VIEW</button><a href="${url}" download class="btn-action btn-down" style="background:var(--orange);">SAVE</a></div></div>`;
                });
            });
        };
        socket.on('refresh_downloads', () => { if (actionType === 'share') fetchSharedFiles(); });
    </script>

    {% elif mode == 'vault_locked' %}
    <!-- ================= OPTIONAL PASSWORD LOCK SCREEN ================= -->
    <div class="box box-pink" style="max-width:400px; width:100%; text-align:center;">
        <div style="font-size:3.5rem; margin-bottom:8px;">🔒</div>
        <h2 style="color:var(--pink);">PROTECTED VAULT</h2>
        <p style="color:#aaa; font-size:0.86rem; margin-bottom:16px;">Enter the password to unlock this QR content.</p>
        {% if error_msg %}
        <p style="color:#ff4d6d; font-weight:bold; font-size:0.86rem; margin-bottom:10px;">{{ error_msg }}</p>
        {% endif %}
        <form method="POST">
            <input type="password" name="password" class="neon-input" style="text-align:center; font-size:1.1rem; margin-bottom:14px;" placeholder="Enter Password" required autofocus>
            <button type="submit" class="btn">🔓 UNLOCK VAULT</button>
        </form>
    </div>

    {% elif mode == 'permanent_view' %}
    <!-- ================= PERMANENT VAULT VIEW (+ GIFT UNWRAP ANIMATION) ================= -->
    <canvas id="confetti-canvas"></canvas>
    <div style="width:100%; max-width:500px; margin:20px auto;">

        {% if vault.unwrap_anim %}
        <div id="gift-unwrap-stage" class="gift-stage" onclick="unwrapGift()">
            <div class="gift-box-icon">🎁</div>
            <h1 style="color:var(--gold); font-size:1.6rem; margin-top:12px;">You Got a Special Drop!</h1>
            {% if vault.caption %}
            <p style="color:#fff; font-weight:bold; font-size:1.05rem; margin-top:8px;">{{ vault.caption }}</p>
            {% endif %}
            <p style="color:#ddd; font-size:0.88rem; margin-top:12px;">👇 Tap anywhere to unwrap 👇</p>
        </div>
        {% endif %}

        <div id="vault-actual-content" class="box box-green" style="{{ 'display:none;' if vault.unwrap_anim else '' }}">
            <div style="text-align:center; margin-bottom:16px;">
                <span class="badge badge-perm">♾️ PERMANENT VAULT</span>
                {% if vault.caption %}
                <h1 style="color:#fff; font-size:1.45rem; margin-top:8px; text-shadow:0 0 14px var(--green);">{{ vault.caption }}</h1>
                {% endif %}
            </div>

            {% if vault.links %}
            <h2 style="color:var(--cyan); font-size:0.88rem; margin-bottom:10px;">🔗 SHARED LINKS</h2>
            {% for link in vault.links %}
            <div class="file-list-item" style="border-left-color:var(--cyan);">
                <div style="font-weight:bold; color:var(--cyan); white-space:nowrap; overflow:hidden; text-overflow:ellipsis; width:58%;" title="{{ link }}">{{ link }}</div>
                <div style="display:flex; gap:6px;">
                    <button class="btn-action" style="background:#333; color:#fff;" onclick="copyText('{{ link }}')">📋</button>
                    <a href="{{ link }}" target="_blank" rel="noopener" class="btn-action btn-view">OPEN</a>
                </div>
            </div>
            {% endfor %}
            {% endif %}

            {% if vault.files %}
            <h2 style="color:var(--green); font-size:0.88rem; margin:12px 0 10px;">📁 ATTACHED FILES</h2>
            {% for f in vault.files %}
            <div class="file-list-item" style="border-left-color:var(--green);">
                <div style="font-weight:bold; color:#fff; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; width:52%;" title="{{ f }}">{{ f }}</div>
                <div style="display:flex; gap:6px;">
                    <a href="/get_perm_file/{{ vault.id }}/{{ f | urlencode }}" target="_blank" class="btn-action btn-view">VIEW</a>
                    <a href="/get_perm_file/{{ vault.id }}/{{ f | urlencode }}?dl=1" class="btn-action btn-down">SAVE</a>
                </div>
            </div>
            {% endfor %}
            {% endif %}
        </div>
    </div>

    <script>
        const redirectAfterUnwrap = "{{ redirect_after_unwrap }}";
        function copyText(txt) { navigator.clipboard.writeText(txt).then(() => alert("Copied! 📋")); }

        function launchConfetti() {
            const c = document.getElementById('confetti-canvas');
            const ctx = c.getContext('2d');
            c.width = window.innerWidth; c.height = window.innerHeight;
            const colors = ['#00f3ff', '#ff007f', '#ffd700', '#00ff66', '#9d00ff', '#ff6600'];
            const pieces = Array.from({length: 120}, () => ({
                x: c.width / 2, y: c.height / 2,
                vx: (Math.random() - 0.5) * 16, vy: (Math.random() - 0.7) * 18,
                s: Math.random() * 8 + 4, col: colors[Math.floor(Math.random() * colors.length)],
                rot: Math.random() * 360, vr: (Math.random() - 0.5) * 12
            }));
            let frames = 0;
            function step() {
                ctx.clearRect(0, 0, c.width, c.height);
                pieces.forEach(p => {
                    p.x += p.vx; p.y += p.vy; p.vy += 0.45; p.rot += p.vr;
                    ctx.save(); ctx.translate(p.x, p.y); ctx.rotate(p.rot * Math.PI / 180);
                    ctx.fillStyle = p.col; ctx.fillRect(-p.s/2, -p.s/2, p.s, p.s * 0.6);
                    ctx.restore();
                });
                if (++frames < 110) requestAnimationFrame(step);
                else ctx.clearRect(0, 0, c.width, c.height);
            }
            step();
        }

        function unwrapGift() {
            const stage = document.getElementById('gift-unwrap-stage');
            stage.classList.add('opening');
            launchConfetti();
            setTimeout(() => {
                stage.style.display = 'none';
                if (redirectAfterUnwrap) {
                    window.location.href = redirectAfterUnwrap;
                } else {
                    document.getElementById('vault-actual-content').style.display = 'block';
                }
            }, 420);
        }
    </script>

    {% elif mode == 'vault_not_found' %}
    <div class="box box-pink" style="text-align:center; max-width:400px; width:100%;">
        <h1 style="font-size:3rem;">🚫</h1>
        <h2 style="color:var(--pink); margin-top:8px;">VAULT NOT FOUND</h2>
        <p style="color:#aaa; margin-top:6px; font-size:0.9rem;">This QR vault does not exist.</p>
    </div>
    {% endif %}
    </div>

    <!-- ================= INTERACTIVE NEURON / ATOMIC CONNECTION ENGINE ================= -->
    <script>
        (function initNeuronBackground() {
            const canvas = document.getElementById('neuron-bg');
            if (!canvas) return;
            const ctx = canvas.getContext('2d');

            let W = canvas.width = window.innerWidth;
            let H = canvas.height = window.innerHeight;
            const colors = ['#00f3ff', '#9d00ff', '#ff007f', '#00ff66'];
            const mouse = { x: null, y: null, radius: 185 };

            function getNodeCount() { return W < 700 ? 42 : 85; }

            let nodes = [];
            function createNodes() {
                const count = getNodeCount();
                nodes = [];
                for (let i = 0; i < count; i++) {
                    nodes.push({
                        x: Math.random() * W,
                        y: Math.random() * H,
                        vx: (Math.random() - 0.5) * 0.85,
                        vy: (Math.random() - 0.5) * 0.85,
                        r: Math.random() * 2.4 + 2.2,
                        color: colors[i % colors.length],
                        phase: Math.random() * Math.PI * 2
                    });
                }
            }

            window.addEventListener('resize', () => {
                W = canvas.width = window.innerWidth;
                H = canvas.height = window.innerHeight;
                createNodes();
            });
            window.addEventListener('mousemove', e => { mouse.x = e.clientX; mouse.y = e.clientY; });
            window.addEventListener('mouseleave', () => { mouse.x = null; mouse.y = null; });
            window.addEventListener('touchmove', e => {
                if (e.touches && e.touches.length) { mouse.x = e.touches[0].clientX; mouse.y = e.touches[0].clientY; }
            }, { passive: true });
            window.addEventListener('touchend', () => { mouse.x = null; mouse.y = null; });

            createNodes();

            let tick = 0;
            function animate() {
                tick += 0.025;
                ctx.clearRect(0, 0, W, H);

                const connectDist = W < 700 ? 115 : 155;

                for (let i = 0; i < nodes.length; i++) {
                    const n = nodes[i];
                    n.x += n.vx;
                    n.y += n.vy;
                    if (n.x < 0 || n.x > W) n.vx *= -1;
                    if (n.y < 0 || n.y > H) n.vy *= -1;

                    if (mouse.x !== null) {
                        const dx = mouse.x - n.x, dy = mouse.y - n.y;
                        const dist = Math.hypot(dx, dy);
                        if (dist > 30 && dist < mouse.radius) {
                            n.x += (dx / dist) * 0.35;
                            n.y += (dy / dist) * 0.35;
                        }
                    }
                }

                for (let i = 0; i < nodes.length; i++) {
                    const a = nodes[i];
                    for (let j = i + 1; j < nodes.length; j++) {
                        const b = nodes[j];
                        const dist = Math.hypot(a.x - b.x, a.y - b.y);
                        if (dist < connectDist) {
                            const alpha = (1 - dist / connectDist) * 0.55;
                            const grad = ctx.createLinearGradient(a.x, a.y, b.x, b.y);
                            grad.addColorStop(0, a.color);
                            grad.addColorStop(1, b.color);
                            ctx.save();
                            ctx.globalAlpha = alpha;
                            ctx.strokeStyle = grad;
                            ctx.lineWidth = 1.25;
                            ctx.beginPath(); ctx.moveTo(a.x, a.y); ctx.lineTo(b.x, b.y); ctx.stroke();
                            ctx.restore();
                        }
                    }
                    if (mouse.x !== null) {
                        const md = Math.hypot(a.x - mouse.x, a.y - mouse.y);
                        if (md < mouse.radius) {
                            ctx.save();
                            ctx.globalAlpha = (1 - md / mouse.radius) * 0.75;
                            ctx.strokeStyle = '#00f3ff';
                            ctx.lineWidth = 1.4;
                            ctx.beginPath(); ctx.moveTo(a.x, a.y); ctx.lineTo(mouse.x, mouse.y); ctx.stroke();
                            ctx.restore();
                        }
                    }
                }

                for (let i = 0; i < nodes.length; i++) {
                    const n = nodes[i];
                    const pulse = 1 + Math.sin(tick * 2 + n.phase) * 0.25;

                    ctx.save();
                    ctx.globalAlpha = 0.22;
                    ctx.strokeStyle = n.color;
                    ctx.lineWidth = 1;
                    ctx.beginPath(); ctx.arc(n.x, n.y, n.r * 3.1 * pulse, 0, Math.PI * 2); ctx.stroke();
                    ctx.restore();

                    ctx.save();
                    ctx.shadowColor = n.color;
                    ctx.shadowBlur = 14;
                    ctx.fillStyle = n.color;
                    ctx.beginPath(); ctx.arc(n.x, n.y, n.r * pulse, 0, Math.PI * 2); ctx.fill();
                    ctx.fillStyle = '#ffffff';
                    ctx.beginPath(); ctx.arc(n.x, n.y, n.r * 0.45, 0, Math.PI * 2); ctx.fill();
                    ctx.restore();
                }

                requestAnimationFrame(animate);
            }

            animate();
        })();
    </script>
</body>
</html>
"""

if __name__ == '__main__':
    port = int(os.environ.get("PORT", 5000))
    socketio.run(app, host='0.0.0.0', port=port, debug=False)
