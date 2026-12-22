import os
import io
import json
import base64
import time
import uuid
import shutil
import zipfile
import threading
import random
import re
from urllib.parse import urlparse
from flask import Flask, request, jsonify, send_from_directory, render_template_string
from flask_socketio import SocketIO, emit
import qrcode
from werkzeug.utils import secure_filename

app = Flask(__name__)
app.config['SECRET_KEY'] = 'neon-ultimate-vault-v6'
socketio = SocketIO(app, cors_allowed_origins="*", async_mode='threading')

app.config['MAX_CONTENT_LENGTH'] = 1000 * 1024 * 1024  # 1GB Max

# --- Server Folders Setup ---
BASE_DIR = os.path.abspath(os.path.dirname(__file__))
UPLOAD_FOLDER = os.path.join(BASE_DIR, 'vault_uploads')
TEMP_FOLDER = os.path.join(BASE_DIR, 'vault_temp')
PERMANENT_FOLDER = os.path.join(BASE_DIR, 'vault_permanent')
DB_FILE = os.path.join(PERMANENT_FOLDER, 'vaults_db.json')

os.makedirs(UPLOAD_FOLDER, exist_ok=True)
os.makedirs(TEMP_FOLDER, exist_ok=True)
os.makedirs(PERMANENT_FOLDER, exist_ok=True)

DB_LOCK = threading.Lock()

def load_perm_db():
    with DB_LOCK:
        if not os.path.exists(DB_FILE):
            return {}
        try:
            with open(DB_FILE, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception:
            return {}

def save_perm_db(data):
    with DB_LOCK:
        with open(DB_FILE, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=2, ensure_ascii=False)

# --- SESSION & PIN VARIABLES ---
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

# ================= BACKGROUND THREAD (SELF-DESTRUCT FOR TEMP ONLY) =================
def auto_destruct_worker():
    global TEMP_SHARE_LINKS, TEMP_SHARE_TIMESTAMP
    while True:
        time.sleep(5)
        current_time = time.time()

        # 1. Clean LAPTOP RECEIVE Files (60s)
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

        # 2. Clean ONE-TIME PHONE DOWNLOAD Files & Links (60s)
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

def generate_qr_base64(url, action='share', high_contrast=False):
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_H,
        box_size=12,
        border=2
    )
    qr.add_data(url)
    qr.make(fit=True)
    if high_contrast:
        img = qr.make_image(fill_color="#0b0b18", back_color="#ffffff")
    else:
        fill_color = "#00f3ff" if action == 'receive' else "#ff6600"
        img = qr.make_image(fill_color=fill_color, back_color="#0a0a12")
    buf = io.BytesIO()
    img.save(buf, format='PNG')
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()

# ================= ROUTES =================
@app.route('/')
def index():
    return render_template_string(HTML_TEMPLATE, mode='laptop')

@app.route('/auth')
def phone_view():
    token = request.args.get('token')
    action = request.args.get('action')
    if token == SESSION_TOKEN:
        return render_template_string(HTML_TEMPLATE, mode='phone_auth', phone_action=action)
    return "<h1>403 FORBIDDEN - INVALID SECURITY TOKEN (PLEASE SCAN LATEST QR)</h1>", 403

@app.route('/v/<vault_id>')
def permanent_vault_view(vault_id):
    if not re.match(r'^[a-zA-Z0-9_-]+$', vault_id):
        return "<h1>404 - INVALID VAULT ID</h1>", 404
    db = load_perm_db()
    vault = db.get(vault_id)
    if not vault:
        return render_template_string(HTML_TEMPLATE, mode='vault_not_found'), 404

    vault_dir = os.path.join(PERMANENT_FOLDER, vault_id)
    existing_files = [
        f for f in vault.get('files', [])
        if os.path.exists(os.path.join(vault_dir, f))
    ]
    vault_copy = dict(vault)
    vault_copy['files'] = existing_files
    return render_template_string(HTML_TEMPLATE, mode='permanent_view', vault=vault_copy)

@app.route('/api/verify_pin', methods=['POST'])
def verify_pin():
    data = request.json or {}
    action = data.get('action')
    pin = str(data.get('pin', '')).strip()

    if action == 'receive' and pin and pin == RECEIVE_PIN:
        return jsonify({'status': 'success'})
    elif action == 'share' and pin and pin == SEND_PIN:
        return jsonify({'status': 'success'})

    return jsonify({'status': 'error'})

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
    host_url = request.host_url.rstrip('/')
    url = f"{host_url}/auth?token={SESSION_TOKEN}&action={action}"

    return jsonify({'url': url, 'qr': generate_qr_base64(url, action), 'pin': current_pin})

@app.route('/get_file/<path:filename>')
def get_file(filename):
    return send_from_directory(UPLOAD_FOLDER, filename)

@app.route('/get_perm_file/<vault_id>/<path:filename>')
def get_perm_file(vault_id, filename):
    if not re.match(r'^[a-zA-Z0-9_-]+$', vault_id):
        return "Invalid Vault", 400
    vault_dir = os.path.join(PERMANENT_FOLDER, vault_id)
    return send_from_directory(vault_dir, filename)

@app.route('/api/upload', methods=['POST'])
def handle_upload():
    # PHONE -> LAPTOP (Receive - Unchanged)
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
    # LAPTOP -> PHONE (File OR Link, One-Time OR Permanent)
    try:
        global SEND_PIN, TEMP_SHARE_LINKS, TEMP_SHARE_TIMESTAMP

        share_mode = request.form.get('mode', 'temp').strip().lower()
        content_type = request.form.get('content_type', 'file').strip().lower()
        caption = request.form.get('caption', '').strip()

        files = [f for f in request.files.getlist('files') if f and f.filename] if content_type == 'file' else []
        links = parse_links(request.form.get('links', '')) if content_type == 'link' else []

        if content_type == 'file' and not files:
            return jsonify({'status': 'error', 'msg': 'Please select or drop at least one file!'}), 400
        if content_type == 'link' and not links:
            return jsonify({'status': 'error', 'msg': 'Please paste at least one valid link!'}), 400

        host_url = request.host_url.rstrip('/')

        # -------- PERMANENT QR MODE --------
        if share_mode == 'permanent':
            vault_id = uuid.uuid4().hex[:8]
            vault_dir = os.path.join(PERMANENT_FOLDER, vault_id)
            os.makedirs(vault_dir, exist_ok=True)

            saved_files = []
            for idx, file in enumerate(files):
                safe_name = get_safe_filename(file.filename)
                dest_path = os.path.join(vault_dir, safe_name)
                if os.path.exists(dest_path):
                    name, ext = os.path.splitext(safe_name)
                    safe_name = f"{name}_{idx}{ext}"
                    dest_path = os.path.join(vault_dir, safe_name)
                file.save(dest_path)
                saved_files.append(safe_name)

            display_title = caption if caption else auto_vault_label(saved_files, links)
            db = load_perm_db()
            db[vault_id] = {
                'id': vault_id,
                'title': display_title,
                'caption': caption,
                'content_type': content_type,
                'links': links,
                'files': saved_files,
                'created_at': int(time.time())
            }
            save_perm_db(db)

            url = f"{host_url}/v/{vault_id}"
            qr_b64 = generate_qr_base64(url, 'permanent', high_contrast=True)

            return jsonify({
                'status': 'success',
                'mode': 'permanent',
                'vault_id': vault_id,
                'caption': caption,
                'url': url,
                'pin': None,
                'qr': qr_b64
            })

        # -------- ONE-TIME TEMP MODE --------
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
        url = f"{host_url}/auth?token={SESSION_TOKEN}&action=share"
        qr_b64 = generate_qr_base64(url, 'share', high_contrast=True)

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
    return jsonify({
        'files': files,
        'links': TEMP_SHARE_LINKS
    })

@app.route('/api/list_permanent')
def list_permanent():
    db = load_perm_db()
    host_url = request.host_url.rstrip('/')
    items = []
    for vid, v in sorted(db.items(), key=lambda x: x[1].get('created_at', 0), reverse=True):
        url = f"{host_url}/v/{vid}"
        items.append({
            'id': vid,
            'title': v.get('title', 'Permanent Drop'),
            'file_count': len(v.get('files', [])),
            'link_count': len(v.get('links', [])),
            'created_at': v.get('created_at', 0),
            'url': url
        })
    return jsonify({'vaults': items})

@app.route('/api/permanent_qr/<vault_id>')
def get_permanent_qr(vault_id):
    db = load_perm_db()
    vault = db.get(vault_id)
    if not vault:
        return jsonify({'status': 'error', 'msg': 'Vault not found'}), 404
    host_url = request.host_url.rstrip('/')
    url = f"{host_url}/v/{vault_id}"
    return jsonify({
        'status': 'success',
        'mode': 'permanent',
        'vault_id': vault_id,
        'caption': vault.get('caption', ''),
        'url': url,
        'qr': generate_qr_base64(url, 'permanent', high_contrast=True)
    })

@app.route('/api/delete_permanent/<vault_id>', methods=['DELETE'])
def delete_permanent(vault_id):
    if not re.match(r'^[a-zA-Z0-9_-]+$', vault_id):
        return jsonify({'status': 'error'}), 400
    db = load_perm_db()
    if vault_id in db:
        del db[vault_id]
        save_perm_db(db)
    vault_dir = os.path.join(PERMANENT_FOLDER, vault_id)
    if os.path.exists(vault_dir):
        shutil.rmtree(vault_dir, ignore_errors=True)
    return jsonify({'status': 'success'})

# ================= SOCKET EVENTS =================
@socketio.on('connect')
def handle_connect():
    ua = request.headers.get('User-Agent', '')
    is_mobile = bool(re.search(r'Mobile|Android|iPhone|iPad', ua))
    CONNECTED_DEVICES[request.sid] = "📱 Mobile Device" if is_mobile else "💻 Command Node"
    emit('update_radar', {'devices': list(CONNECTED_DEVICES.values())}, broadcast=True)

@socketio.on('disconnect')
def handle_disconnect():
    if request.sid in CONNECTED_DEVICES:
        del CONNECTED_DEVICES[request.sid]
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
            --bg: #05050a;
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
            background-image:
                radial-gradient(circle at center, rgba(157, 0, 255, 0.14) 0%, transparent 60%),
                linear-gradient(rgba(0, 243, 255, 0.05) 1px, transparent 1px),
                linear-gradient(90deg, rgba(0, 243, 255, 0.05) 1px, transparent 1px);
            background-size: 100% 100%, 40px 40px, 40px 40px;
            animation: gridMove 20s linear infinite;
        }
        @keyframes gridMove {
            0% { background-position: center, 0px 0px, 0px 0px; }
            100% { background-position: center, 40px 40px, 40px 40px; }
        }

        .box {
            background: linear-gradient(145deg, rgba(15,15,25,0.96), rgba(6,6,16,0.96));
            padding: 18px;
            border-radius: 15px;
            border: 1px solid rgba(255,255,255,0.07);
            box-shadow: 0 10px 35px rgba(0,0,0,0.7);
            position: relative;
        }
        .box-cyan { border-top: 3px solid var(--cyan); box-shadow: 0 -4px 20px rgba(0,243,255,0.18); }
        .box-pink { border-top: 3px solid var(--pink); box-shadow: 0 -4px 20px rgba(255,0,127,0.18); }
        .box-orange { border-top: 3px solid var(--orange); box-shadow: 0 -4px 20px rgba(255,102,0,0.18); }
        .box-purple { border-top: 3px solid var(--purple); box-shadow: 0 -4px 20px rgba(157,0,255,0.18); overflow: hidden; }
        .box-green { border-top: 3px solid var(--green); box-shadow: 0 -4px 20px rgba(0,255,102,0.18); }

        .radar-scan-line {
            position: absolute;
            top: 0; left: 0; width: 100%; height: 3px;
            background: var(--purple);
            box-shadow: 0 0 15px var(--purple), 0 0 30px var(--purple);
            animation: scanRadar 3s linear infinite;
            z-index: 0;
            opacity: 0.7;
        }
        @keyframes scanRadar { 0% { top: -10%; opacity: 0; } 10% { opacity: 1; } 90% { opacity: 1; } 100% { top: 110%; opacity: 0; } }

        .grid-container { display: grid; grid-template-columns: 1fr 1fr; gap: 18px; max-width: 960px; width: 100%; position: relative; z-index: 1; align-items: start; }
        h2 { margin-bottom: 12px; font-size: 1.02rem; text-transform: uppercase; letter-spacing: 1px; text-shadow: 0 0 10px currentColor; position: relative; z-index: 2; }
        .pin-display { font-size: 2.5rem; letter-spacing: 12px; text-align: center; font-weight: 900; color: var(--text); text-shadow: 0 0 18px currentColor; margin: 6px 0; }

        .btn {
            background: linear-gradient(45deg, var(--purple), var(--pink));
            color: var(--text);
            padding: 12px;
            border: none;
            border-radius: 10px;
            cursor: pointer;
            transition: 0.25s;
            width: 100%;
            text-transform: uppercase;
            font-weight: 800;
            font-size: 0.95rem;
            letter-spacing: 0.5px;
        }
        .btn:hover { filter: brightness(1.16); transform: scale(1.01); }

        .btn-action {
            color: #000;
            border: none;
            padding: 7px 12px;
            border-radius: 7px;
            font-weight: bold;
            cursor: pointer;
            text-decoration: none;
            font-size: 0.8rem;
            text-align: center;
            display: inline-block;
            transition: 0.2s;
        }
        .btn-view { background: var(--cyan); box-shadow: 0 0 10px rgba(0,243,255,0.4); }
        .btn-down { background: var(--green); box-shadow: 0 0 10px rgba(0,255,102,0.4); }
        .btn-del  { background: #ff3b5c; color: #fff; box-shadow: 0 0 10px rgba(255,59,92,0.35); }
        .btn-action:hover { background: #fff; color: #000; box-shadow: 0 0 12px #fff; transform: scale(1.04); }

        .home-container { display: flex; gap: 45px; justify-content: center; align-items: center; flex-wrap: wrap; }
        .big-circle {
            width: 240px; height: 240px; border-radius: 50%;
            display: flex; flex-direction: column; justify-content: center; align-items: center;
            cursor: pointer; transition: 0.4s;
            background: rgba(10,10,15,0.85);
            border: 4px solid rgba(255,255,255,0.1);
            box-shadow: 0 0 30px rgba(0,0,0,0.5);
            backdrop-filter: blur(5px);
        }
        .big-circle h1 { font-size: 4.5rem; margin-bottom: 8px; text-shadow: 0 0 20px currentColor; }
        .big-circle h2 { font-size: 1.65rem; font-weight: 900; text-shadow: 0 0 10px currentColor; color: #fff; }
        .circle-receive:hover { border-color: var(--cyan); box-shadow: 0 0 45px var(--cyan); transform: scale(1.05); }
        .circle-receive:hover h2 { color: var(--cyan); }
        .circle-send:hover { border-color: var(--orange); box-shadow: 0 0 45px var(--orange); transform: scale(1.05); }
        .circle-send:hover h2 { color: var(--orange); }

        /* MODE & CONTENT SWITCHERS */
        .switch-row {
            display: grid;
            grid-template-columns: 1fr 1fr;
            gap: 8px;
            background: rgba(0,0,0,0.55);
            padding: 5px;
            border-radius: 10px;
            border: 1px solid rgba(255,255,255,0.08);
            margin-bottom: 12px;
        }
        .mode-btn, .tab-btn {
            padding: 9px 8px;
            border: 1.5px solid transparent;
            border-radius: 8px;
            background: transparent;
            color: #999;
            font-weight: 800;
            cursor: pointer;
            transition: 0.2s;
            font-size: 0.82rem;
        }
        .mode-btn.active-temp {
            background: rgba(255,102,0,0.16);
            border-color: var(--orange);
            color: var(--orange);
            box-shadow: 0 0 12px rgba(255,102,0,0.25);
        }
        .mode-btn.active-perm {
            background: rgba(0,255,102,0.14);
            border-color: var(--green);
            color: var(--green);
            box-shadow: 0 0 12px rgba(0,255,102,0.25);
        }
        .tab-btn.active-tab {
            background: rgba(0,243,255,0.14);
            border-color: var(--cyan);
            color: var(--cyan);
            box-shadow: 0 0 12px rgba(0,243,255,0.22);
        }

        /* COMPACT DROPZONE & LINK BOX */
        .drop-zone {
            border: 2px dashed rgba(255,102,0,0.55);
            border-radius: 12px;
            padding: 22px 14px;
            text-align: center;
            cursor: pointer;
            background: rgba(255,255,255,0.02);
            transition: 0.25s;
            margin-bottom: 14px;
        }
        .drop-zone:hover, .drop-zone.dragover {
            border-color: var(--cyan);
            background: rgba(0,243,255,0.07);
            box-shadow: 0 0 18px rgba(0,243,255,0.18);
        }
        .link-box-wrap {
            background: rgba(0,0,0,0.5);
            border: 1.5px solid rgba(0,243,255,0.35);
            border-radius: 12px;
            padding: 12px;
            margin-bottom: 14px;
        }
        .neon-input {
            width: 100%;
            background: rgba(0,0,0,0.65);
            border: 1px solid rgba(255,255,255,0.15);
            color: #fff;
            border-radius: 9px;
            padding: 9px 11px;
            font-size: 0.88rem;
            outline: none;
            transition: 0.2s;
        }
        .neon-input:focus {
            border-color: var(--cyan);
            box-shadow: 0 0 10px rgba(0,243,255,0.25);
        }

        /* COMPACT QR STUDIO & FRAMES */
        .frame-pills {
            display: flex;
            flex-wrap: wrap;
            gap: 6px;
            justify-content: center;
            margin: 10px 0;
        }
        .frame-pill {
            padding: 5px 10px;
            border-radius: 18px;
            border: 1px solid rgba(255,255,255,0.18);
            background: rgba(255,255,255,0.04);
            color: #ccc;
            cursor: pointer;
            font-size: 0.76rem;
            font-weight: 700;
            transition: 0.2s;
        }
        .frame-pill:hover { border-color: var(--cyan); color: #fff; }
        .frame-pill.active {
            background: linear-gradient(45deg, var(--cyan), var(--purple));
            color: #fff;
            border-color: transparent;
            box-shadow: 0 0 12px rgba(0,243,255,0.45);
            transform: scale(1.04);
        }

        /* COMPACT CANVAS PREVIEW ON SCREEN (HD ON DOWNLOAD) */
        #styled-qr-canvas {
            max-width: 280px;
            max-height: 295px;
            width: auto;
            height: auto;
            border-radius: 12px;
            box-shadow: 0 8px 28px rgba(0,0,0,0.75);
            display: block;
            margin: 8px auto;
        }

        .opt-text-bar {
            display: flex;
            align-items: center;
            justify-content: center;
            gap: 8px;
            margin: 8px 0 6px;
        }
        .opt-toggle-btn {
            background: rgba(255,255,255,0.06);
            border: 1px dashed rgba(255,255,255,0.25);
            color: #bbb;
            font-size: 0.76rem;
            font-weight: 700;
            padding: 5px 11px;
            border-radius: 14px;
            cursor: pointer;
            transition: 0.2s;
        }
        .opt-toggle-btn:hover, .opt-toggle-btn.open {
            border-color: var(--cyan);
            color: var(--cyan);
            background: rgba(0,243,255,0.1);
        }

        .progress-circle { width: 100px; height: 100px; border-radius: 50%; background: conic-gradient(var(--orange) 0%, #222 0%); display: flex; align-items: center; justify-content: center; margin: 14px auto; box-shadow: 0 0 15px rgba(255, 102, 0, 0.35); }
        .progress-circle-inner { width: 82px; height: 82px; border-radius: 50%; background: var(--bg); display: flex; align-items: center; justify-content: center; font-size: 1.4rem; font-weight: bold; color: var(--orange); text-shadow: 0 0 10px var(--orange); }

        .file-list-item {
            padding: 10px 12px;
            background: rgba(0,0,0,0.55);
            border-radius: 9px;
            margin-bottom: 8px;
            border-left: 4px solid var(--cyan);
            display: flex;
            justify-content: space-between;
            align-items: center;
            gap: 8px;
            position: relative;
            z-index: 2;
        }
        .badge {
            display: inline-block;
            padding: 3px 8px;
            border-radius: 6px;
            font-size: 0.7rem;
            font-weight: 800;
            text-transform: uppercase;
            letter-spacing: 0.5px;
        }
        .badge-perm { background: rgba(0,255,102,0.16); color: var(--green); border: 1px solid var(--green); }
        .badge-temp { background: rgba(255,102,0,0.16); color: var(--orange); border: 1px solid var(--orange); }

        @keyframes blink { 0% { opacity: 1; } 50% { opacity: 0.3; } 100% { opacity: 1; } }
        .blinking-text { animation: blink 1.5s infinite; color: var(--orange); text-align: center; margin-top: 10px; font-weight: bold; font-size: 0.95rem; }

        .modal-overlay { position: fixed; top: 0; left: 0; width: 100%; height: 100%; background: rgba(0,0,0,0.78); z-index: 1000; display: none; align-items: center; justify-content: center; backdrop-filter: blur(5px); }
        .modal-content { background: #111; padding: 28px; border-radius: 18px; border: 2px solid var(--cyan); text-align: center; box-shadow: 0 0 35px var(--cyan); animation: popIn 0.3s ease; max-width: 360px; width: 90%; }
        @keyframes popIn { 0% { transform: scale(0.7); opacity: 0; } 100% { transform: scale(1); opacity: 1; } }

        @media (max-width: 820px) { .grid-container { grid-template-columns: 1fr; } }
    </style>
</head>
<body>

    <div class="modal-overlay" id="success-modal">
        <div class="modal-content">
            <h1 style="font-size: 2.8rem; margin-bottom: 8px;">🚀</h1>
            <h2 id="modal-title" style="color: var(--cyan); margin-bottom: 8px;">QR Ready!</h2>
            <p id="modal-desc" style="color: #aaa; font-size: 0.9rem;">Your styled QR is ready to scan.</p>
            <button class="btn" style="margin-top:16px; background:var(--cyan); color:#000;" onclick="document.getElementById('success-modal').style.display='none'">Awesome</button>
        </div>
    </div>

    {% if mode == 'laptop' %}

    <div id="home-view" class="home-container">
        <div class="big-circle circle-receive" onclick="openReceive()">
            <h1 style="color:var(--cyan);">📥</h1>
            <h2>RECEIVE</h2>
        </div>
        <div class="big-circle circle-send" onclick="openSend()">
            <h1 style="color:var(--orange);">📤</h1>
            <h2>SEND</h2>
        </div>
    </div>

    <!-- ================= RECEIVE VIEW (UNCHANGED) ================= -->
    <div id="receive-view" style="display:none; width:100%; max-width:1050px;">
        <button class="btn-action" style="background:#444; color:#fff; margin-bottom: 16px;" onclick="goHome()">🔙 MAIN MENU</button>
        <div class="grid-container">
            <div class="box box-cyan">
                <h2 style="color:var(--cyan); text-align:center;">SCAN TO SEND FILES TO LAPTOP</h2>
                <div class="pin-display" id="receive-pin" style="color:var(--cyan);">****</div>

                <div id="qr-receive-section" style="text-align:center; margin-top:12px;">
                    <img id="qr-receive-img" src="" width="185" style="border-radius:10px; box-shadow:0 0 20px var(--cyan);">

                    <div style="display:flex; gap:10px; justify-content:center; margin-top:14px;">
                        <button class="btn-action btn-down" onclick="downloadQR('qr-receive-img', 'Receive')">⬇️ SAVE</button>
                        <button class="btn-action btn-view" onclick="shareQR('qr-receive-img')">🔗 SHARE</button>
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

    <!-- ================= CLEAN & COMPACT SEND VIEW ================= -->
    <div id="send-view" style="display:none; width:100%; max-width:960px; margin:auto;">
        <button class="btn-action" style="background:#444; color:#fff; margin-bottom: 14px;" onclick="goHome()">🔙 MAIN MENU</button>

        <div class="grid-container">
            <!-- LEFT: COMPACT CREATOR + SAVED PERMANENT QRs -->
            <div style="display:flex; flex-direction:column; gap:16px;">
                <div class="box box-orange" id="send-creator-box">
                    <h2 id="send-header-title" style="color:var(--orange); text-align:center;">📤 SEND VIA QR</h2>

                    <!-- 1. ONE-TIME vs PERMANENT -->
                    <div class="switch-row">
                        <button class="mode-btn active-temp" id="btn-mode-temp" onclick="setShareMode('temp')">⏱️ ONE-TIME (PIN)</button>
                        <button class="mode-btn" id="btn-mode-perm" onclick="setShareMode('permanent')">♾️ PERMANENT QR</button>
                    </div>

                    <!-- 2. FILE vs LINK (ONLY ONE SHOWS AT A TIME) -->
                    <div class="switch-row">
                        <button class="tab-btn active-tab" id="tab-file" onclick="setContentType('file')">📁 FILE</button>
                        <button class="tab-btn" id="tab-link" onclick="setContentType('link')">🔗 LINK</button>
                    </div>

                    <!-- PANEL A: FILE DROP -->
                    <div id="panel-file">
                        <input type="file" id="share-input" multiple style="display:none;" onchange="handleSendFilesPicked(this.files)">
                        <div class="drop-zone" id="send-drop-zone" onclick="document.getElementById('share-input').click()">
                            <div style="font-size:2rem;">📂</div>
                            <p style="color:#ddd; font-weight:600; font-size:0.88rem; margin-top:5px;">Drop Files Here or Click to Browse</p>
                            <p id="selected-files-summary" style="color:var(--cyan); font-size:0.8rem; margin-top:6px;"></p>
                        </div>
                    </div>

                    <!-- PANEL B: LINK PASTE -->
                    <div id="panel-link" style="display:none;">
                        <div class="link-box-wrap">
                            <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:8px;">
                                <span style="font-size:0.78rem; color:var(--cyan); font-weight:700;">🔗 PASTE LINK(S)</span>
                                <button type="button" class="btn-action btn-view" style="padding:4px 9px; font-size:0.72rem;" onclick="pasteLinkFromClipboard()">📋 PASTE</button>
                            </div>
                            <textarea id="share-links-input" class="neon-input" rows="3" placeholder="https://youtube.com/...&#10;(Multiple links? One per line)"></textarea>
                        </div>
                    </div>

                    <!-- GENERATE BUTTON -->
                    <button class="btn" id="generate-qr-btn" onclick="uploadToPhone()" style="background: linear-gradient(45deg, var(--orange), var(--pink));">
                        🚀 GENERATE ONE-TIME QR
                    </button>

                    <!-- PROGRESS -->
                    <div id="processing-state" style="display:none; text-align:center;">
                        <div class="blinking-text">⏳ CREATING QR...</div>
                        <div id="laptop-progress" class="progress-circle">
                            <div class="progress-circle-inner" id="laptop-progress-text">0%</div>
                        </div>
                    </div>
                </div>

                <!-- SAVED PERMANENT VAULTS MANAGER -->
                <div class="box box-green">
                    <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:10px;">
                        <h2 style="color:var(--green); margin:0; font-size:0.92rem;">♾️ SAVED PERMANENT QRs</h2>
                        <button class="btn-action btn-view" style="padding:4px 9px; font-size:0.72rem;" onclick="loadPermanentVaults()">🔄</button>
                    </div>
                    <div id="permanent-vault-list" style="max-height:175px; overflow-y:auto; padding-right:3px;">
                        <p style="color:#666; font-style:italic; font-size:0.84rem;">No permanent QRs yet.</p>
                    </div>
                </div>
            </div>

            <!-- RIGHT: COMPACT STYLED QR STUDIO -->
            <div class="box box-cyan" id="qr-studio-box" style="text-align:center;">
                <h2 style="color:var(--cyan);">🎨 STYLED QR STUDIO</h2>

                <div id="qr-placeholder" style="padding: 50px 15px; color:#666; font-style:italic; font-size:0.9rem;">
                    Select a File or paste a Link and hit <b>Generate</b> to customize your QR frame!
                </div>

                <div id="qr-share-section" style="display:none;">
                    <div id="qr-mode-badge-wrap" style="margin-bottom:4px;"></div>

                    <div id="pin-wrapper" style="display:none;">
                        <div class="pin-display" id="send-pin" style="color:var(--orange);">****</div>
                    </div>

                    <!-- 10 FRAME STYLE PILLS -->
                    <div class="frame-pills">
                        <button class="frame-pill active" data-frame="gift" onclick="selectFrame('gift', this)">🎁 Gift</button>
                        <button class="frame-pill" data-frame="toffee" onclick="selectFrame('toffee', this)">🍬 Toffee</button>
                        <button class="frame-pill" data-frame="love" onclick="selectFrame('love', this)">💌 Letter</button>
                        <button class="frame-pill" data-frame="ticket" onclick="selectFrame('ticket', this)">🎟️ Ticket</button>
                        <button class="frame-pill" data-frame="cyber" onclick="selectFrame('cyber', this)">⚡ Cyber</button>
                        <button class="frame-pill" data-frame="gamer" onclick="selectFrame('gamer', this)">🎮 Gamer</button>
                        <button class="frame-pill" data-frame="royal" onclick="selectFrame('royal', this)">👑 Royal</button>
                        <button class="frame-pill" data-frame="phone" onclick="selectFrame('phone', this)">📱 Phone</button>
                        <button class="frame-pill" data-frame="floral" onclick="selectFrame('floral', this)">🌸 Floral</button>
                        <button class="frame-pill" data-frame="polaroid" onclick="selectFrame('polaroid', this)">📸 Polaroid</button>
                    </div>

                    <!-- COMPACT CANVAS PREVIEW -->
                    <canvas id="styled-qr-canvas" width="600" height="600"></canvas>

                    <!-- OPTIONAL QR TEXT TOGGLE -->
                    <div class="opt-text-bar">
                        <button type="button" class="opt-toggle-btn" id="opt-text-btn" onclick="toggleOptionalText()">✏️ Add Text on QR (Optional)</button>
                    </div>
                    <div id="opt-text-wrap" style="display:none; max-width:300px; margin:0 auto 8px;">
                        <input type="text" id="qr-caption-input" class="neon-input" style="text-align:center; padding:7px 10px; font-size:0.84rem;" placeholder="Optional text (leave empty for clean QR)" maxlength="26" oninput="redrawStyledQR()">
                    </div>

                    <!-- ACTIONS -->
                    <div style="display:flex; gap:8px; justify-content:center; flex-wrap:wrap; margin-top:10px;">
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
        let activeQRFrame = 'gift';
        let activeQRUrl = '';
        let activeQRMode = 'temp';

        socket.on('clear_files', () => {
            document.getElementById('file-list').innerHTML = '<p style="color:#555; font-style:italic;">Listening for files...</p>';
        });

        function escapeHtml(str) {
            return String(str).replace(/[&<>"']/g, m => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]));
        }

        function goHome() {
            document.getElementById('home-view').style.display = 'flex';
            document.getElementById('receive-view').style.display = 'none';
            document.getElementById('send-view').style.display = 'none';
        }

        function openReceive() {
            document.getElementById('home-view').style.display = 'none';
            document.getElementById('receive-view').style.display = 'block';
            fetch('/api/qr/receive?reset=1').then(r => r.json()).then(data => {
                document.getElementById('receive-pin').innerText = data.pin;
                document.getElementById('qr-receive-img').src = data.qr;
            });
            fetchReceivedFiles();
        }

        function openSend() {
            document.getElementById('home-view').style.display = 'none';
            document.getElementById('send-view').style.display = 'block';
            loadPermanentVaults();
        }

        function setShareMode(mode) {
            currentShareMode = mode;
            const btnTemp = document.getElementById('btn-mode-temp');
            const btnPerm = document.getElementById('btn-mode-perm');
            const box = document.getElementById('send-creator-box');
            const genBtn = document.getElementById('generate-qr-btn');
            const header = document.getElementById('send-header-title');

            if (mode === 'permanent') {
                btnTemp.className = 'mode-btn';
                btnPerm.className = 'mode-btn active-perm';
                box.className = 'box box-green';
                header.style.color = 'var(--green)';
                genBtn.style.background = 'linear-gradient(45deg, #00c853, #00f3ff)';
                genBtn.style.color = '#000';
                genBtn.innerText = '♾️ GENERATE PERMANENT QR';
            } else {
                btnTemp.className = 'mode-btn active-temp';
                btnPerm.className = 'mode-btn';
                box.className = 'box box-orange';
                header.style.color = 'var(--orange)';
                genBtn.style.background = 'linear-gradient(45deg, var(--orange), var(--pink))';
                genBtn.style.color = '#fff';
                genBtn.innerText = '🚀 GENERATE ONE-TIME QR';
            }
        }

        function setContentType(type) {
            currentContentType = type;
            document.getElementById('tab-file').className = type === 'file' ? 'tab-btn active-tab' : 'tab-btn';
            document.getElementById('tab-link').className = type === 'link' ? 'tab-btn active-tab' : 'tab-btn';
            document.getElementById('panel-file').style.display = type === 'file' ? 'block' : 'none';
            document.getElementById('panel-link').style.display = type === 'link' ? 'block' : 'none';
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
            const isHidden = wrap.style.display === 'none';
            wrap.style.display = isHidden ? 'block' : 'none';
            btn.classList.toggle('open', isHidden);
            if (isHidden) {
                document.getElementById('qr-caption-input').focus();
            }
        }

        // DRAG & DROP HANDLERS
        const dropZone = document.getElementById('send-drop-zone');
        ['dragenter', 'dragover'].forEach(evt => {
            dropZone.addEventListener(evt, e => { e.preventDefault(); dropZone.classList.add('dragover'); });
        });
        ['dragleave', 'drop'].forEach(evt => {
            dropZone.addEventListener(evt, e => { e.preventDefault(); dropZone.classList.remove('dragover'); });
        });
        dropZone.addEventListener('drop', e => {
            if (e.dataTransfer.files && e.dataTransfer.files.length) {
                handleSendFilesPicked(e.dataTransfer.files);
            }
        });

        function handleSendFilesPicked(fileList) {
            selectedFilesList = Array.from(fileList);
            const summary = document.getElementById('selected-files-summary');
            if (!selectedFilesList.length) {
                summary.innerText = '';
            } else {
                const names = selectedFilesList.slice(0, 2).map(f => f.name).join(', ');
                const extra = selectedFilesList.length > 2 ? ` +${selectedFilesList.length - 2} more` : '';
                summary.innerText = `✅ ${selectedFilesList.length} file(s): ${names}${extra}`;
            }
        }

        function uploadToPhone() {
            const linksVal = document.getElementById('share-links-input').value.trim();

            if (currentContentType === 'file' && !selectedFilesList.length) {
                alert("Please drop or select a file first!");
                return;
            }
            if (currentContentType === 'link' && !linksVal) {
                alert("Please paste at least one link first!");
                return;
            }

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
            if (currentContentType === 'file') {
                selectedFilesList.forEach(f => fd.append('files', f));
            } else {
                fd.append('links', linksVal);
            }

            const xhr = new XMLHttpRequest();
            xhr.open('POST', '/api/share_to_phone', true);

            xhr.upload.onprogress = function(e) {
                if (e.lengthComputable) {
                    const percent = Math.round((e.loaded / e.total) * 100);
                    progressText.innerText = percent + "%";
                    progressContainer.style.background = `conic-gradient(var(--orange) ${percent}%, #222 ${percent}%)`;
                }
            };

            xhr.onload = function() {
                processState.style.display = 'none';
                progressText.innerText = "0%";
                progressContainer.style.background = `conic-gradient(var(--orange) 0%, #222 0%)`;
                btn.style.display = 'block';

                try {
                    const res = JSON.parse(xhr.responseText);
                    if (xhr.status !== 200 || res.status !== 'success') {
                        alert(res.msg || "Upload failed!");
                        return;
                    }

                    showQRInStudio(res);

                    // Clear inputs after generating
                    selectedFilesList = [];
                    document.getElementById('share-input').value = '';
                    document.getElementById('selected-files-summary').innerText = '';
                    document.getElementById('share-links-input').value = '';

                    if (res.mode === 'permanent') {
                        loadPermanentVaults();
                    } else {
                        socket.emit('notify_upload');
                    }
                } catch (err) {
                    alert("Processing error! Please try again.");
                }
            };

            xhr.onerror = function() {
                processState.style.display = 'none';
                btn.style.display = 'block';
                alert("Network Error occurred!");
            };

            xhr.send(fd);
        }

        function showQRInStudio(data) {
            activeQRUrl = data.url;
            activeQRMode = data.mode;

            const capInput = document.getElementById('qr-caption-input');
            if (typeof data.caption === 'string') {
                capInput.value = data.caption;
            }

            document.getElementById('qr-placeholder').style.display = 'none';
            document.getElementById('qr-share-section').style.display = 'block';

            const badgeWrap = document.getElementById('qr-mode-badge-wrap');
            const pinWrap = document.getElementById('pin-wrapper');

            if (data.mode === 'permanent') {
                badgeWrap.innerHTML = '<span class="badge badge-perm">♾️ PERMANENT QR</span>';
                pinWrap.style.display = 'none';
            } else {
                badgeWrap.innerHTML = '<span class="badge badge-temp">⏱️ ONE-TIME (60s)</span>';
                pinWrap.style.display = 'block';
                document.getElementById('send-pin').innerText = data.pin;
            }

            const img = new Image();
            img.onload = () => {
                activeQRImage = img;
                redrawStyledQR();
            };
            img.src = data.qr;
        }

        function selectFrame(frameName, btnEl) {
            activeQRFrame = frameName;
            document.querySelectorAll('.frame-pill').forEach(b => b.classList.remove('active'));
            if (btnEl) btnEl.classList.add('active');
            redrawStyledQR();
        }

        // ============== 10 STYLED QR CANVAS FRAMES ==============
        function drawRoundRect(ctx, x, y, w, h, r) {
            ctx.beginPath();
            ctx.moveTo(x + r, y);
            ctx.lineTo(x + w - r, y);
            ctx.quadraticCurveTo(x + w, y, x + w, y + r);
            ctx.lineTo(x + w, y + h - r);
            ctx.quadraticCurveTo(x + w, y + h, x + w - r, y + h);
            ctx.lineTo(x + r, y + h);
            ctx.quadraticCurveTo(x, y + h, x, y + h - r);
            ctx.lineTo(x, y + r);
            ctx.quadraticCurveTo(x, y, x + r, y);
            ctx.closePath();
        }

        function redrawStyledQR() {
            if (!activeQRImage) return;
            const canvas = document.getElementById('styled-qr-canvas');
            const ctx = canvas.getContext('2d');
            const label = document.getElementById('qr-caption-input').value.trim().slice(0, 26);

            switch (activeQRFrame) {
                case 'gift':
                    canvas.width = 600; canvas.height = label ? 690 : 600;
                    drawGiftFrame(ctx, canvas.width, canvas.height, activeQRImage, label);
                    break;
                case 'toffee':
                    canvas.width = 760; canvas.height = 460;
                    drawToffeeFrame(ctx, 760, 460, activeQRImage, label);
                    break;
                case 'love':
                    canvas.width = 600; canvas.height = label ? 680 : 610;
                    drawLoveFrame(ctx, canvas.width, canvas.height, activeQRImage, label);
                    break;
                case 'ticket':
                    canvas.width = 740; canvas.height = 440;
                    drawTicketFrame(ctx, 740, 440, activeQRImage, label);
                    break;
                case 'cyber':
                    canvas.width = 600; canvas.height = label ? 680 : 600;
                    drawCyberFrame(ctx, canvas.width, canvas.height, activeQRImage, label);
                    break;
                case 'gamer':
                    canvas.width = 600; canvas.height = label ? 680 : 600;
                    drawGamerFrame(ctx, canvas.width, canvas.height, activeQRImage, label);
                    break;
                case 'royal':
                    canvas.width = 600; canvas.height = label ? 680 : 600;
                    drawRoyalFrame(ctx, canvas.width, canvas.height, activeQRImage, label);
                    break;
                case 'phone':
                    canvas.width = 520; canvas.height = 700;
                    drawPhoneFrame(ctx, 520, 700, activeQRImage, label);
                    break;
                case 'floral':
                    canvas.width = 600; canvas.height = label ? 680 : 600;
                    drawFloralFrame(ctx, canvas.width, canvas.height, activeQRImage, label);
                    break;
                case 'polaroid':
                    canvas.width = 600; canvas.height = 700;
                    drawPolaroidFrame(ctx, 600, 700, activeQRImage, label);
                    break;
            }
        }

        // 1. GIFT WRAPPER
        function drawGiftFrame(ctx, W, H, qrImg, label) {
            const bg = ctx.createLinearGradient(0, 0, W, H);
            bg.addColorStop(0, '#c81d4e');
            bg.addColorStop(0.5, '#ff2a6d');
            bg.addColorStop(1, '#7b1fa2');
            ctx.fillStyle = bg;
            ctx.fillRect(0, 0, W, H);

            ctx.save();
            ctx.strokeStyle = 'rgba(255,255,255,0.10)';
            ctx.lineWidth = 18;
            for (let i = -H; i < W + H; i += 55) {
                ctx.beginPath(); ctx.moveTo(i, 0); ctx.lineTo(i + H, H); ctx.stroke();
            }
            ctx.restore();

            const ribV = ctx.createLinearGradient(W/2 - 34, 0, W/2 + 34, 0);
            ribV.addColorStop(0, '#b8860b'); ribV.addColorStop(0.5, '#ffe57f'); ribV.addColorStop(1, '#b8860b');
            ctx.fillStyle = ribV;
            ctx.fillRect(W/2 - 34, 0, 68, H);

            const ribH = ctx.createLinearGradient(0, 310, 0, 375);
            ribH.addColorStop(0, '#b8860b'); ribH.addColorStop(0.5, '#ffe57f'); ribH.addColorStop(1, '#b8860b');
            ctx.fillStyle = ribH;
            ctx.fillRect(0, 312, W, 62);

            // Bow
            ctx.save();
            ctx.translate(W/2, 92);
            ctx.fillStyle = '#ffd54f'; ctx.strokeStyle = '#ffab00'; ctx.lineWidth = 5;
            ctx.beginPath(); ctx.moveTo(0,0); ctx.bezierCurveTo(-125,-85,-140,52,0,14); ctx.fill(); ctx.stroke();
            ctx.beginPath(); ctx.moveTo(0,0); ctx.bezierCurveTo(125,-85,140,52,0,14); ctx.fill(); ctx.stroke();
            drawRoundRect(ctx, -25, -18, 50, 44, 14); ctx.fillStyle = '#ffca28'; ctx.fill(); ctx.stroke();
            ctx.restore();

            // QR Card
            ctx.save();
            ctx.shadowColor = 'rgba(0,0,0,0.45)'; ctx.shadowBlur = 26; ctx.shadowOffsetY = 10;
            drawRoundRect(ctx, 115, 160, 370, 370, 26);
            ctx.fillStyle = '#ffffff'; ctx.fill();
            ctx.restore();
            ctx.lineWidth = 6; ctx.strokeStyle = '#ffd700';
            drawRoundRect(ctx, 115, 160, 370, 370, 26); ctx.stroke();
            ctx.drawImage(qrImg, 138, 183, 324, 324);

            if (label) {
                drawRoundRect(ctx, 85, 565, 430, 82, 18);
                ctx.fillStyle = 'rgba(15, 10, 25, 0.9)'; ctx.fill();
                ctx.lineWidth = 3; ctx.strokeStyle = '#ffd700'; ctx.stroke();
                ctx.fillStyle = '#ffffff'; ctx.font = '900 28px Segoe UI, sans-serif'; ctx.textAlign = 'center';
                ctx.fillText('🎁 ' + label, W/2, 616);
            }
        }

        // 2. TOFFEE WRAPPER
        function drawToffeeFrame(ctx, W, H, qrImg, label) {
            const bg = ctx.createRadialGradient(W/2, H/2, 60, W/2, H/2, 450);
            bg.addColorStop(0, '#1e0b36'); bg.addColorStop(1, '#07040e');
            ctx.fillStyle = bg; ctx.fillRect(0, 0, W, H);

            const candyGrad = ctx.createLinearGradient(0, 60, 0, H - 60);
            candyGrad.addColorStop(0, '#ff007f'); candyGrad.addColorStop(0.5, '#ff8a00'); candyGrad.addColorStop(1, '#ff007f');

            // Left & Right twisted ends
            [[155, 35, 55, 25], [W-155, W-35, W-55, W-25]].forEach(([x0, x1, x2, x3]) => {
                ctx.beginPath();
                ctx.moveTo(x0, 185); ctx.lineTo(x1, 90); ctx.lineTo(x2, 140); ctx.lineTo(x3, 185);
                ctx.lineTo(x2, 230); ctx.lineTo(x3, 275); ctx.lineTo(x2, 325); ctx.lineTo(x1, 370);
                ctx.lineTo(x0, 275); ctx.closePath();
                ctx.fillStyle = candyGrad; ctx.fill();
                ctx.lineWidth = 4; ctx.strokeStyle = '#ffd700'; ctx.stroke();
            });

            ctx.save();
            ctx.shadowColor = 'rgba(255,0,127,0.5)'; ctx.shadowBlur = 28;
            drawRoundRect(ctx, 145, 45, W - 290, H - 90, 72);
            const bodyGrad = ctx.createLinearGradient(145, 45, W - 145, H - 45);
            bodyGrad.addColorStop(0, '#ff1e8e'); bodyGrad.addColorStop(0.5, '#ff7b00'); bodyGrad.addColorStop(1, '#9d00ff');
            ctx.fillStyle = bodyGrad; ctx.fill();
            ctx.restore();

            ctx.save();
            drawRoundRect(ctx, 145, 45, W - 290, H - 90, 72); ctx.clip();
            ctx.fillStyle = 'rgba(255,255,255,0.14)';
            for (let x = 80; x < W; x += 62) {
                ctx.beginPath(); ctx.moveTo(x, 0); ctx.lineTo(x + 26, 0); ctx.lineTo(x - 100, H); ctx.lineTo(x - 126, H); ctx.closePath(); ctx.fill();
            }
            ctx.restore();

            drawRoundRect(ctx, 145, 45, W - 290, H - 90, 72);
            ctx.lineWidth = 6; ctx.strokeStyle = '#ffd700'; ctx.stroke();

            const qrY = label ? 68 : 96;
            const qrS = label ? 256 : 268;
            drawRoundRect(ctx, (W - qrS)/2, qrY, qrS, qrS, 22);
            ctx.fillStyle = '#ffffff'; ctx.fill();
            ctx.drawImage(qrImg, (W - qrS)/2 + 16, qrY + 16, qrS - 32, qrS - 32);

            if (label) {
                drawRoundRect(ctx, 200, 342, 360, 48, 24);
                ctx.fillStyle = 'rgba(10,5,20,0.86)'; ctx.fill();
                ctx.fillStyle = '#fff'; ctx.font = '900 22px Segoe UI, sans-serif'; ctx.textAlign = 'center';
                ctx.fillText('🍬 ' + label, W/2, 374);
            }
        }

        // 3. LOVE LETTER / ENVELOPE
        function drawLoveFrame(ctx, W, H, qrImg, label) {
            const bg = ctx.createLinearGradient(0, 0, W, H);
            bg.addColorStop(0, '#ff758c'); bg.addColorStop(1, '#ff7eb3');
            ctx.fillStyle = bg; ctx.fillRect(0, 0, W, H);

            // Soft cream envelope body
            ctx.save();
            ctx.shadowColor = 'rgba(120, 0, 45, 0.35)'; ctx.shadowBlur = 30; ctx.shadowOffsetY = 12;
            drawRoundRect(ctx, 48, 85, W - 96, H - 130, 26);
            ctx.fillStyle = '#fff5f7'; ctx.fill();
            ctx.restore();

            // Envelope top V-flap
            ctx.beginPath();
            ctx.moveTo(52, 95); ctx.lineTo(W/2, 235); ctx.lineTo(W - 52, 95); ctx.closePath();
            ctx.fillStyle = '#ffd1dc'; ctx.fill();
            ctx.lineWidth = 3; ctx.strokeStyle = '#ff9eb5'; ctx.stroke();

            // Wax heart seal
            ctx.beginPath();
            ctx.arc(W/2, 108, 34, 0, Math.PI * 2);
            ctx.fillStyle = '#e6194b'; ctx.fill();
            ctx.font = '32px Segoe UI'; ctx.textAlign = 'center';
            ctx.fillText('💌', W/2, 119);

            // QR Card
            drawRoundRect(ctx, 115, 168, 370, 370, 22);
            ctx.fillStyle = '#ffffff'; ctx.fill();
            ctx.lineWidth = 4; ctx.strokeStyle = '#ff4d79'; ctx.stroke();
            ctx.drawImage(qrImg, 138, 191, 324, 324);

            if (label) {
                ctx.fillStyle = '#b80f3e';
                ctx.font = 'italic 900 30px Georgia, serif';
                ctx.textAlign = 'center';
                ctx.fillText('❤️ ' + label + ' ❤️', W/2, 602);
            }
        }

        // 4. VIP CONCERT / CINEMA TICKET
        function drawTicketFrame(ctx, W, H, qrImg, label) {
            ctx.fillStyle = '#090914'; ctx.fillRect(0, 0, W, H);

            // Ticket shape with side cutouts
            ctx.save();
            ctx.shadowColor = 'rgba(255, 200, 0, 0.35)'; ctx.shadowBlur = 24;
            const tGrad = ctx.createLinearGradient(35, 40, W - 35, H - 40);
            tGrad.addColorStop(0, '#ff9a00'); tGrad.addColorStop(0.5, '#ff2e63'); tGrad.addColorStop(1, '#6a00ff');
            drawRoundRect(ctx, 36, 40, W - 72, H - 80, 24);
            ctx.fillStyle = tGrad; ctx.fill();
            ctx.restore();

            // Side notches
            ctx.fillStyle = '#090914';
            ctx.beginPath(); ctx.arc(36, H/2, 26, 0, Math.PI * 2); ctx.fill();
            ctx.beginPath(); ctx.arc(W - 36, H/2, 26, 0, Math.PI * 2); ctx.fill();

            // Dashed tear line
            ctx.save();
            ctx.setLineDash([12, 10]);
            ctx.strokeStyle = 'rgba(255,255,255,0.65)'; ctx.lineWidth = 4;
            ctx.beginPath(); ctx.moveTo(275, 58); ctx.lineTo(275, H - 58); ctx.stroke();
            ctx.restore();

            // Left stub info
            ctx.fillStyle = '#fff'; ctx.textAlign = 'center';
            ctx.font = '900 34px Segoe UI, sans-serif';
            ctx.fillText('VIP PASS', 158, 155);
            ctx.font = 'bold 20px Segoe UI, sans-serif';
            ctx.fillStyle = '#ffe57f';
            ctx.fillText('★ ADMIT ONE ★', 158, 195);

            ctx.fillStyle = '#ffffff';
            ctx.font = '900 22px Segoe UI, sans-serif';
            ctx.fillText(label ? label.slice(0, 14) : 'SCAN TO ENTER', 158, 285);
            ctx.font = '600 15px monospace';
            ctx.fillStyle = 'rgba(255,255,255,0.85)';
            ctx.fillText('NO. 002026-PRO', 158, 338);

            // Right QR Box
            drawRoundRect(ctx, 325, 76, 288, 288, 20);
            ctx.fillStyle = '#ffffff'; ctx.fill();
            ctx.drawImage(qrImg, 343, 94, 252, 252);
        }

        // 5. CYBER NEON
        function drawCyberFrame(ctx, W, H, qrImg, label) {
            const accent = activeQRMode === 'permanent' ? '#00ff66' : '#00f3ff';
            ctx.fillStyle = '#070712'; ctx.fillRect(0, 0, W, H);

            ctx.strokeStyle = 'rgba(0, 243, 255, 0.08)'; ctx.lineWidth = 1;
            for (let i = 0; i < W; i += 30) { ctx.beginPath(); ctx.moveTo(i, 0); ctx.lineTo(i, H); ctx.stroke(); }
            for (let j = 0; j < H; j += 30) { ctx.beginPath(); ctx.moveTo(0, j); ctx.lineTo(W, j); ctx.stroke(); }

            ctx.save();
            ctx.shadowColor = accent; ctx.shadowBlur = 22;
            ctx.strokeStyle = accent; ctx.lineWidth = 5;
            drawRoundRect(ctx, 26, 26, W - 52, H - 52, 24); ctx.stroke();
            ctx.restore();

            const qx = 110, qy = 110, qs = 380;
            drawRoundRect(ctx, qx, qy, qs, qs, 20);
            ctx.fillStyle = '#ffffff'; ctx.fill();
            ctx.drawImage(qrImg, qx + 22, qy + 22, qs - 44, qs - 44);

            // Corner HUD brackets
            ctx.strokeStyle = '#ff007f'; ctx.lineWidth = 7;
            const b = 36;
            [[qx-14,qy-14,1,1],[qx+qs+14,qy-14,-1,1],[qx-14,qy+qs+14,1,-1],[qx+qs+14,qy+qs+14,-1,-1]].forEach(([cx,cy,dx,dy]) => {
                ctx.beginPath(); ctx.moveTo(cx + dx*b, cy); ctx.lineTo(cx, cy); ctx.lineTo(cx, cy + dy*b); ctx.stroke();
            });

            if (label) {
                drawRoundRect(ctx, 80, 540, 440, 78, 16);
                ctx.fillStyle = 'rgba(255, 0, 127, 0.16)'; ctx.fill();
                ctx.strokeStyle = '#ff007f'; ctx.lineWidth = 3; ctx.stroke();
                ctx.fillStyle = '#ffffff'; ctx.font = '900 28px Segoe UI, sans-serif'; ctx.textAlign = 'center';
                ctx.fillText('⚡ ' + label, W/2, 589);
            }
        }

        // 6. GAMER RGB CARD
        function drawGamerFrame(ctx, W, H, qrImg, label) {
            ctx.fillStyle = '#0a0a10'; ctx.fillRect(0, 0, W, H);

            // RGB Outer Border
            const rgb = ctx.createLinearGradient(0, 0, W, H);
            rgb.addColorStop(0, '#00f3ff'); rgb.addColorStop(0.35, '#9d00ff'); rgb.addColorStop(0.7, '#ff007f'); rgb.addColorStop(1, '#00ff66');
            drawRoundRect(ctx, 18, 18, W - 36, H - 36, 28);
            ctx.fillStyle = rgb; ctx.fill();

            drawRoundRect(ctx, 30, 30, W - 60, H - 60, 22);
            ctx.fillStyle = '#11111e'; ctx.fill();

            // Top gamer bar
            ctx.fillStyle = '#00f3ff';
            ctx.font = '900 22px Segoe UI, sans-serif'; ctx.textAlign = 'center';
            ctx.fillText('🎮 PLAYER READY // SCAN QR 🎮', W/2, 78);

            // Diagonal neon accent bars
            ctx.fillStyle = 'rgba(157, 0, 255, 0.22)';
            ctx.beginPath(); ctx.moveTo(30, 160); ctx.lineTo(W-30, 110); ctx.lineTo(W-30, 190); ctx.lineTo(30, 240); ctx.closePath(); ctx.fill();

            drawRoundRect(ctx, 110, 112, 380, 380, 20);
            ctx.fillStyle = '#ffffff'; ctx.fill();
            ctx.lineWidth = 5; ctx.strokeStyle = rgb; ctx.stroke();
            ctx.drawImage(qrImg, 132, 134, 336, 336);

            if (label) {
                drawRoundRect(ctx, 85, 532, 430, 80, 16);
                ctx.fillStyle = '#1b1b2f'; ctx.fill();
                ctx.lineWidth = 3; ctx.strokeStyle = '#00ff66'; ctx.stroke();
                ctx.fillStyle = '#00ff66'; ctx.font = '900 28px Segoe UI, sans-serif';
                ctx.fillText(label.toUpperCase(), W/2, 582);
            }
        }

        // 7. ROYAL GOLD
        function drawRoyalFrame(ctx, W, H, qrImg, label) {
            const bg = ctx.createLinearGradient(0, 0, W, H);
            bg.addColorStop(0, '#0f0c14'); bg.addColorStop(1, '#1c1508');
            ctx.fillStyle = bg; ctx.fillRect(0, 0, W, H);

            const gold = ctx.createLinearGradient(0, 0, W, H);
            gold.addColorStop(0, '#bf953f'); gold.addColorStop(0.45, '#fcf6ba'); gold.addColorStop(0.75, '#b38728'); gold.addColorStop(1, '#fbf5b7');

            ctx.strokeStyle = gold; ctx.lineWidth = 8;
            drawRoundRect(ctx, 25, 25, W - 50, H - 50, 20); ctx.stroke();
            ctx.lineWidth = 2;
            drawRoundRect(ctx, 42, 42, W - 84, H - 84, 14); ctx.stroke();

            ctx.fillStyle = gold; ctx.font = 'bold 30px Georgia, serif'; ctx.textAlign = 'center';
            ctx.fillText('👑 VIP VAULT 👑', W/2, 95);

            drawRoundRect(ctx, 115, 125, 370, 370, 18);
            ctx.fillStyle = '#ffffff'; ctx.fill();
            ctx.lineWidth = 5; ctx.strokeStyle = gold; ctx.stroke();
            ctx.drawImage(qrImg, 137, 147, 326, 326);

            if (label) {
                ctx.fillStyle = '#fcf6ba'; ctx.font = 'bold 30px Georgia, serif';
                ctx.fillText('✦ ' + label + ' ✦', W/2, 578);
            }
        }

        // 8. SMARTPHONE MOCKUP FRAME
        function drawPhoneFrame(ctx, W, H, qrImg, label) {
            const bg = ctx.createLinearGradient(0, 0, W, H);
            bg.addColorStop(0, '#0f2027'); bg.addColorStop(0.5, '#203a43'); bg.addColorStop(1, '#2c5364');
            ctx.fillStyle = bg; ctx.fillRect(0, 0, W, H);

            // Outer phone metallic chassis
            ctx.save();
            ctx.shadowColor = 'rgba(0,0,0,0.6)'; ctx.shadowBlur = 30; ctx.shadowOffsetY = 14;
            drawRoundRect(ctx, 56, 32, W - 112, H - 64, 54);
            ctx.fillStyle = '#181822'; ctx.fill();
            ctx.restore();
            ctx.lineWidth = 5; ctx.strokeStyle = '#4c5468';
            drawRoundRect(ctx, 56, 32, W - 112, H - 64, 54); ctx.stroke();

            // Inner glowing screen
            drawRoundRect(ctx, 74, 50, W - 148, H - 100, 40);
            const scr = ctx.createLinearGradient(74, 50, W - 74, H - 50);
            scr.addColorStop(0, '#14142b'); scr.addColorStop(1, '#1e1038');
            ctx.fillStyle = scr; ctx.fill();

            // Dynamic island pill
            drawRoundRect(ctx, W/2 - 58, 66, 116, 26, 13);
            ctx.fillStyle = '#000'; ctx.fill();

            // QR Card on screen
            drawRoundRect(ctx, 102, 135, 316, 316, 24);
            ctx.fillStyle = '#ffffff'; ctx.fill();
            ctx.drawImage(qrImg, 118, 151, 284, 284);

            // Bottom label or subtle scan icon
            ctx.textAlign = 'center';
            ctx.fillStyle = '#00f3ff';
            ctx.font = 'bold 24px Segoe UI, sans-serif';
            ctx.fillText(label || 'SCAN WITH CAMERA', W/2, 535);

            // Home bar
            drawRoundRect(ctx, W/2 - 65, H - 72, 130, 8, 4);
            ctx.fillStyle = 'rgba(255,255,255,0.45)'; ctx.fill();
        }

        // 9. AESTHETIC FLORAL PASTEL
        function drawFloralFrame(ctx, W, H, qrImg, label) {
            const bg = ctx.createLinearGradient(0, 0, W, H);
            bg.addColorStop(0, '#fbc2eb'); bg.addColorStop(0.5, '#a6c1ee'); bg.addColorStop(1, '#fde2e4');
            ctx.fillStyle = bg; ctx.fillRect(0, 0, W, H);

            // Soft white frosted card
            drawRoundRect(ctx, 42, 42, W - 84, H - 84, 34);
            ctx.fillStyle = 'rgba(255,255,255,0.72)'; ctx.fill();
            ctx.lineWidth = 4; ctx.strokeStyle = '#ffffff'; ctx.stroke();

            // Corner flowers
            ctx.font = '46px Segoe UI'; ctx.textAlign = 'center';
            ctx.fillText('🌸', 86, 100);
            ctx.fillText('✨', W - 86, 100);
            ctx.fillText('✨', 86, H - 68);
            ctx.fillText('🌸', W - 86, H - 68);

            // QR Box
            ctx.save();
            ctx.shadowColor = 'rgba(150, 90, 180, 0.25)'; ctx.shadowBlur = 22;
            drawRoundRect(ctx, 115, 112, 370, 370, 26);
            ctx.fillStyle = '#ffffff'; ctx.fill();
            ctx.restore();
            ctx.drawImage(qrImg, 137, 134, 326, 326);

            if (label) {
                ctx.fillStyle = '#4a2c5a';
                ctx.font = '900 28px Georgia, serif';
                ctx.fillText('🌸 ' + label + ' 🌸', W/2, 574);
            }
        }

        // 10. POLAROID
        function drawPolaroidFrame(ctx, W, H, qrImg, label) {
            const bg = ctx.createLinearGradient(0, 0, W, H);
            bg.addColorStop(0, '#141e30'); bg.addColorStop(1, '#243b55');
            ctx.fillStyle = bg; ctx.fillRect(0, 0, W, H);

            ctx.save();
            ctx.shadowColor = 'rgba(0,0,0,0.55)'; ctx.shadowBlur = 32; ctx.shadowOffsetY = 14;
            drawRoundRect(ctx, 55, 45, 490, 610, 14);
            ctx.fillStyle = '#fafafa'; ctx.fill();
            ctx.restore();

            ctx.fillStyle = '#111'; ctx.fillRect(85, 75, 430, 430);
            ctx.fillStyle = '#ffffff'; ctx.fillRect(92, 82, 416, 416);
            ctx.drawImage(qrImg, 110, 100, 380, 380);

            ctx.fillStyle = '#1a1a2e';
            ctx.font = 'italic bold 32px Georgia, serif'; ctx.textAlign = 'center';
            ctx.fillText(label || '📸 Scan Me', W/2, 590);
        }

        function downloadStyledQR() {
            const canvas = document.getElementById('styled-qr-canvas');
            const a = document.createElement('a');
            a.href = canvas.toDataURL('image/png');
            a.download = `Vault_${activeQRFrame}_QR.png`;
            a.click();
        }

        async function shareStyledQR() {
            const canvas = document.getElementById('styled-qr-canvas');
            canvas.toBlob(async (blob) => {
                try {
                    const file = new File([blob], `Vault_${activeQRFrame}_QR.png`, { type: 'image/png' });
                    if (navigator.canShare && navigator.canShare({ files: [file] })) {
                        await navigator.share({ title: 'Styled QR', files: [file] });
                    } else if (navigator.share) {
                        await navigator.share({ title: 'Styled QR', url: activeQRUrl });
                    } else {
                        copyCurrentVaultLink();
                    }
                } catch (err) {}
            }, 'image/png');
        }

        function copyCurrentVaultLink() {
            if (!activeQRUrl) return;
            navigator.clipboard.writeText(activeQRUrl).then(() => alert("Link Copied! 📋"));
        }

        // ============== PERMANENT VAULTS LIST ==============
        function loadPermanentVaults() {
            fetch('/api/list_permanent')
            .then(r => r.json())
            .then(data => {
                const container = document.getElementById('permanent-vault-list');
                if (!data.vaults || data.vaults.length === 0) {
                    container.innerHTML = '<p style="color:#666; font-style:italic; font-size:0.84rem;">No permanent QRs yet.</p>';
                    return;
                }
                container.innerHTML = '';
                data.vaults.forEach(v => {
                    const badge = v.file_count ? `📁 ${v.file_count} File(s)` : `🔗 ${v.link_count} Link(s)`;
                    container.innerHTML += `
                    <div class="file-list-item" style="border-left-color:var(--green);">
                        <div style="overflow:hidden;">
                            <div style="font-weight:bold; font-size:0.86rem; color:#fff; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;">${escapeHtml(v.title)}</div>
                            <div style="font-size:0.74rem; color:#888; margin-top:2px;">${badge}</div>
                        </div>
                        <div style="display:flex; gap:5px; flex-shrink:0;">
                            <button class="btn-action btn-view" onclick="openSavedPermQR('${v.id}')">QR</button>
                            <a href="${v.url}" target="_blank" class="btn-action btn-down">OPEN</a>
                            <button class="btn-action btn-del" onclick="deletePermVault('${v.id}')">🗑️</button>
                        </div>
                    </div>`;
                });
            });
        }

        function openSavedPermQR(vaultId) {
            fetch(`/api/permanent_qr/${vaultId}`)
            .then(r => r.json())
            .then(data => {
                if (data.status === 'success') {
                    showQRInStudio(data);
                }
            });
        }

        function deletePermVault(vaultId) {
            if (!confirm("Delete this permanent QR vault?")) return;
            fetch(`/api/delete_permanent/${vaultId}`, { method: 'DELETE' })
            .then(r => r.json())
            .then(() => loadPermanentVaults());
        }

        // ============== RECEIVE QR HELPERS (UNCHANGED) ==============
        function downloadQR(imgId, typeName) {
            let imgUrl = document.getElementById(imgId).src;
            let a = document.createElement('a');
            a.href = imgUrl;
            a.download = `Vault_${typeName}_QR.png`;
            a.click();
        }

        async function shareQR(imgId) {
            let imgUrl = document.getElementById(imgId).src;
            try {
                let res = await fetch(imgUrl);
                let blob = await res.blob();
                let file = new File([blob], "Vault_QR.png", { type: "image/png" });
                if (navigator.share) {
                    await navigator.share({ title: 'Vault QR Code', files: [file] });
                } else {
                    alert("Sharing is not supported on this browser.");
                }
            } catch (err) { alert("Error sharing the QR code."); }
        }

        window.fetchReceivedFiles = function() {
            fetch('/api/list_received')
            .then(r => r.json()).then(data => {
                let list = document.getElementById('file-list');
                if (data.files.length === 0) {
                    list.innerHTML = '<p style="color:#555; text-align:center;">Listening for files...</p>';
                    return;
                }
                list.innerHTML = '';
                data.files.forEach(f => {
                    let safeF = encodeURIComponent(f);
                    let url = `/get_file/${safeF}`;
                    list.innerHTML += `
                    <div class="file-list-item" style="border-left-color:var(--cyan);">
                        <div style="font-weight:bold; color:var(--text); white-space:nowrap; overflow:hidden; text-overflow:ellipsis; width:55%;" title="${escapeHtml(f)}">${escapeHtml(f)}</div>
                        <div style="display:flex; gap:5px;">
                            <button class="btn-action btn-view" onclick="window.open('${url}', '_blank')">VIEW</button>
                            <a href="${url}" download class="btn-action btn-down" style="background:var(--cyan); box-shadow: 0 0 10px var(--cyan);">SAVE</a>
                        </div>
                    </div>`;
                });
            });
        }

        socket.on('refresh_uploads', () => { fetchReceivedFiles(); });

        socket.on('update_radar', (data) => {
            let list = document.getElementById('device-list');
            list.innerHTML = data.devices.length ? '' : '<li>Scanning network...</li>';
            data.devices.forEach(d => list.innerHTML += `<li style="margin-bottom:8px; font-weight:bold; text-shadow: 0 0 10px var(--purple);">🟢 ${escapeHtml(d)}</li>`);
        });
    </script>

    {% elif mode == 'phone_auth' %}
    <!-- ================= PHONE LOGIN / PIN PAGE (UNCHANGED) ================= -->
    <style>
        .phone-container { width: 100%; max-width: 420px; margin: 20px auto; position: relative; z-index:2; }
        .pin-input { font-size: 2rem; width: 180px; text-align: center; background: #111; color: var(--cyan); border: 2px solid var(--cyan); border-radius: 8px; padding: 10px; margin: 20px 0; outline: none; }
        .swipe-container { width: 100%; background: #222; border-radius: 50px; height: 60px; position: relative; margin-top: 20px; border: 2px solid var(--cyan); display: none; }
        .swipe-slider { width: 60px; height: 60px; background: linear-gradient(45deg, var(--cyan), var(--purple)); border-radius: 50px; position: absolute; left: 0; top: 0; display: flex; align-items: center; justify-content: center; cursor: pointer; z-index: 2; font-size: 1.5rem; transition: left 0.1s; box-shadow: 0 0 15px var(--cyan); }
        .swipe-text { position: absolute; width: 100%; line-height: 60px; color: #fff; font-weight: bold; z-index: 1; pointer-events: none; text-align: center; }
    </style>
    <div style="text-align:center; width:100%;">
        <div id="step-1" class="phone-container box box-cyan">
            <h1 style="color:var(--cyan);">CYBER VAULT</h1>
            <p style="color:#aaa; font-size: 0.9rem; margin-top:10px;">Enter the PIN shown on the Laptop</p>
            <input type="number" id="pin-input" class="pin-input" placeholder="****">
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
                <div id="download-list" style="text-align:left;">
                    <p style="color:#555; text-align:center;">Empty...</p>
                </div>
            </div>
            {% endif %}
        </div>
    </div>

    <script>
        const socket = io();
        const actionType = "{{ phone_action }}";

        function escapeHtml(str) {
            return String(str).replace(/[&<>"']/g, m => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]));
        }

        function verifyPin() {
            let pin = document.getElementById('pin-input').value;
            fetch('/api/verify_pin', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({pin: pin, action: actionType})
            }).then(r => r.json()).then(data => {
                if (data.status === 'success') {
                    document.getElementById('step-1').style.display = 'none';
                    document.getElementById('step-2').style.display = 'block';
                    if (actionType === 'share') fetchSharedFiles();
                } else {
                    alert("INCORRECT PIN OR EXPIRED. PLEASE CHECK THE LAPTOP SCREEN.");
                }
            });
        }

        if (actionType === 'receive') {
            let slider = document.getElementById('slider');
            let swipeBox = document.getElementById('swipe-box');
            let isDragging = false, startX = 0;

            window.filesSelected = function() {
                let files = document.getElementById('file-input').files;
                if (files.length > 0) {
                    document.getElementById('selection-text').innerText = `${files.length} File(s) Selected`;
                    swipeBox.style.display = 'block';
                    slider.style.left = '0px';
                    document.getElementById('swipe-text').innerText = "SWIPE TO SEND >>>";
                }
            }

            slider.addEventListener('touchstart', (e) => { isDragging = true; startX = e.touches[0].clientX; });
            slider.addEventListener('touchmove', (e) => {
                if (!isDragging) return;
                let move = e.touches[0].clientX - startX;
                let maxMove = swipeBox.clientWidth - slider.clientWidth;
                if (move > 0 && move <= maxMove) slider.style.left = move + 'px';
                if (move >= maxMove - 10) { isDragging = false; triggerUpload(); }
            });
            slider.addEventListener('touchend', () => { if (isDragging) { slider.style.left = '0px'; isDragging = false; } });

            function triggerUpload() {
                document.getElementById('upload-ui').style.display = 'none';
                document.getElementById('progress-container').style.display = 'flex';
                uploadFiles();
            }

            function uploadFiles() {
                let formData = new FormData();
                let files = document.getElementById('file-input').files;
                for (let i = 0; i < files.length; i++) formData.append('files', files[i]);

                let xhr = new XMLHttpRequest();
                xhr.open('POST', '/api/upload', true);

                xhr.upload.onprogress = function(e) {
                    if (e.lengthComputable) {
                        let percent = Math.round((e.loaded / e.total) * 100);
                        document.getElementById('progress-text').innerText = percent + "%";
                        document.getElementById('progress-container').style.background = `conic-gradient(var(--cyan) ${percent}%, #222 ${percent}%)`;
                    }
                };

                xhr.onload = () => {
                    try {
                        if (xhr.status !== 200) throw new Error("Upload Failed");
                        alert("Files Sent to Laptop Successfully! 🚀");
                        document.getElementById('progress-container').style.display = 'none';
                        document.getElementById('progress-text').innerText = "0%";
                        document.getElementById('progress-container').style.background = `conic-gradient(var(--cyan) 0%, #222 0%)`;
                        document.getElementById('upload-ui').style.display = 'block';
                        document.getElementById('file-input').value = "";
                        document.getElementById('selection-text').innerText = "";
                        swipeBox.style.display = 'none';
                        socket.emit('notify_upload');
                    } catch (e) {
                        alert("Error uploading files!\nReason: " + e.message);
                        document.getElementById('progress-container').style.display = 'none';
                        document.getElementById('upload-ui').style.display = 'block';
                    }
                };

                xhr.onerror = () => {
                    alert("Network Error!");
                    document.getElementById('progress-container').style.display = 'none';
                    document.getElementById('upload-ui').style.display = 'block';
                };
                xhr.send(formData);
            }
        }

        window.fetchSharedFiles = function() {
            fetch('/api/list_shared')
            .then(r => r.json()).then(data => {
                let list = document.getElementById('download-list');
                const hasContent = (data.files && data.files.length) || (data.links && data.links.length);
                if (!hasContent) {
                    list.innerHTML = '<p style="color:#555; text-align:center;">Empty or expired...</p>';
                    return;
                }
                list.innerHTML = '';

                (data.links || []).forEach(link => {
                    list.innerHTML += `
                    <div class="file-list-item" style="border-left-color:var(--cyan);">
                        <div style="font-weight:bold; color:var(--cyan); white-space:nowrap; overflow:hidden; text-overflow:ellipsis; width:62%;">${escapeHtml(link)}</div>
                        <a href="${escapeHtml(link)}" target="_blank" rel="noopener" class="btn-action btn-view">OPEN 🔗</a>
                    </div>`;
                });

                (data.files || []).forEach(f => {
                    let safeF = encodeURIComponent(f);
                    let url = `/get_file/${safeF}`;
                    list.innerHTML += `
                    <div class="file-list-item" style="border-left-color:var(--orange);">
                        <div style="font-weight:bold; color:var(--text); white-space:nowrap; overflow:hidden; text-overflow:ellipsis; width:52%;" title="${escapeHtml(f)}">${escapeHtml(f)}</div>
                        <div style="display:flex; gap:5px;">
                            <button class="btn-action btn-view" onclick="window.open('${url}', '_blank')">VIEW</button>
                            <a href="${url}" download class="btn-action btn-down" style="background:var(--orange); box-shadow: 0 0 10px var(--orange);">SAVE</a>
                        </div>
                    </div>`;
                });
            });
        }

        socket.on('refresh_downloads', () => { if (actionType === 'share') fetchSharedFiles(); });
    </script>

    {% elif mode == 'permanent_view' %}
    <!-- ================= PERMANENT FIXED QR CONTENT VIEW ================= -->
    <div style="width:100%; max-width:500px; margin:20px auto;">
        <div class="box box-green">
            <div style="text-align:center; margin-bottom:16px;">
                <span class="badge badge-perm">♾️ PERMANENT VAULT</span>
                {% if vault.caption %}
                <h1 style="color:#fff; font-size:1.5rem; margin-top:8px; text-shadow:0 0 14px var(--green);">{{ vault.caption }}</h1>
                {% endif %}
            </div>

            {% if vault.links %}
            <h2 style="color:var(--cyan); font-size:0.9rem; margin-bottom:10px;">🔗 SHARED LINKS</h2>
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
            <h2 style="color:var(--green); font-size:0.9rem; margin:12px 0 10px;">📁 ATTACHED FILES</h2>
            {% for f in vault.files %}
            <div class="file-list-item" style="border-left-color:var(--green);">
                <div style="font-weight:bold; color:#fff; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; width:52%;" title="{{ f }}">{{ f }}</div>
                <div style="display:flex; gap:6px;">
                    <a href="/get_perm_file/{{ vault.id }}/{{ f | urlencode }}" target="_blank" class="btn-action btn-view">VIEW</a>
                    <a href="/get_perm_file/{{ vault.id }}/{{ f | urlencode }}" download class="btn-action btn-down">SAVE</a>
                </div>
            </div>
            {% endfor %}
            {% endif %}
        </div>
    </div>

    <script>
        function copyText(txt) {
            navigator.clipboard.writeText(txt).then(() => alert("Copied! 📋"));
        }
    </script>

    {% elif mode == 'vault_not_found' %}
    <div class="box box-pink" style="text-align:center; max-width:400px; width:100%;">
        <h1 style="font-size:3rem;">🚫</h1>
        <h2 style="color:var(--pink); margin-top:8px;">VAULT NOT FOUND</h2>
        <p style="color:#aaa; margin-top:6px; font-size:0.9rem;">This permanent QR vault has been deleted.</p>
    </div>
    {% endif %}
</body>
</html>
"""

if __name__ == '__main__':
    port = int(os.environ.get("PORT", 5000))
    socketio.run(app, host='0.0.0.0', port=port, debug=False)
