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
from flask import Flask, request, jsonify, send_from_directory, render_template_string
from flask_socketio import SocketIO, emit
import qrcode
from werkzeug.utils import secure_filename

app = Flask(__name__)
app.config['SECRET_KEY'] = 'neon-ultimate-vault-v5'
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
TEMP_SHARE_NOTE = ""
TEMP_SHARE_TIMESTAMP = 0

CONNECTED_DEVICES = {}

# ================= BACKGROUND THREAD (SELF-DESTRUCT FOR TEMP ONLY) =================
def auto_destruct_worker():
    global TEMP_SHARE_LINKS, TEMP_SHARE_NOTE, TEMP_SHARE_TIMESTAMP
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
            TEMP_SHARE_NOTE = ""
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
        # Clean dark-on-white QR for ultra-fast scanning inside fancy Canvas frames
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

    # Verify files still exist on disk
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
    global RECEIVE_PIN, SEND_PIN, TEMP_SHARE_LINKS, TEMP_SHARE_NOTE, TEMP_SHARE_TIMESTAMP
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
            TEMP_SHARE_NOTE = ""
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
    # LAPTOP -> PHONE (Supports One-Time Temp + Permanent Fixed QR + Files + Links + Notes)
    try:
        global SEND_PIN, TEMP_SHARE_LINKS, TEMP_SHARE_NOTE, TEMP_SHARE_TIMESTAMP

        share_mode = request.form.get('mode', 'temp').strip().lower()
        title = request.form.get('title', '').strip() or ('Permanent Drop' if share_mode == 'permanent' else 'Quick Transfer')
        links = parse_links(request.form.get('links', ''))
        note = request.form.get('note', '').strip()
        files = [f for f in request.files.getlist('files') if f and f.filename]

        if not files and not links and not note:
            return jsonify({'status': 'error', 'msg': 'Please add at least one file, link, or note!'}), 400

        host_url = request.host_url.rstrip('/')

        # -------- PERMANENT QR MODE (FIXED CONTENT FOREVER) --------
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

            db = load_perm_db()
            db[vault_id] = {
                'id': vault_id,
                'title': title,
                'links': links,
                'note': note,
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
                'title': title,
                'url': url,
                'pin': None,
                'qr': qr_b64
            })

        # -------- ONE-TIME TEMP MODE (PIN + 60s AUTO-DESTRUCT) --------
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
        TEMP_SHARE_NOTE = note
        TEMP_SHARE_TIMESTAMP = now if (links or note) else 0

        SEND_PIN = str(random.randint(1000, 9999))
        url = f"{host_url}/auth?token={SESSION_TOKEN}&action=share"
        qr_b64 = generate_qr_base64(url, 'share', high_contrast=True)

        return jsonify({
            'status': 'success',
            'mode': 'temp',
            'title': title,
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
        'links': TEMP_SHARE_LINKS,
        'note': TEMP_SHARE_NOTE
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
            'has_note': bool(v.get('note')),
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
        'title': vault.get('title', 'Permanent Drop'),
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
            padding: 15px;
            display: flex;
            justify-content: center;
            align-items: center;
            min-height: 100vh;
            background-image:
                radial-gradient(circle at center, rgba(157, 0, 255, 0.15) 0%, transparent 60%),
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
            padding: 22px;
            border-radius: 16px;
            border: 1px solid rgba(255,255,255,0.07);
            box-shadow: 0 10px 40px rgba(0,0,0,0.7);
            position: relative;
        }
        .box-cyan { border-top: 3px solid var(--cyan); box-shadow: 0 -5px 25px rgba(0,243,255,0.2); }
        .box-pink { border-top: 3px solid var(--pink); box-shadow: 0 -5px 25px rgba(255,0,127,0.2); }
        .box-orange { border-top: 3px solid var(--orange); box-shadow: 0 -5px 25px rgba(255,102,0,0.2); }
        .box-purple { border-top: 3px solid var(--purple); box-shadow: 0 -5px 25px rgba(157,0,255,0.2); overflow: hidden; }
        .box-green { border-top: 3px solid var(--green); box-shadow: 0 -5px 25px rgba(0,255,102,0.2); }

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

        .grid-container { display: grid; grid-template-columns: 1fr 1fr; gap: 25px; max-width: 1100px; width: 100%; position: relative; z-index: 1; }
        h2 { margin-bottom: 14px; font-size: 1.15rem; text-transform: uppercase; letter-spacing: 1px; text-shadow: 0 0 10px currentColor; position: relative; z-index: 2; }
        .pin-display { font-size: 3.2rem; letter-spacing: 14px; text-align: center; font-weight: 900; color: var(--text); text-shadow: 0 0 20px currentColor; margin: 12px 0; }

        .btn {
            background: linear-gradient(45deg, var(--purple), var(--pink));
            color: var(--text);
            padding: 14px;
            border: none;
            border-radius: 10px;
            cursor: pointer;
            transition: 0.25s;
            width: 100%;
            text-transform: uppercase;
            font-weight: bold;
            font-size: 1.05rem;
            letter-spacing: 0.5px;
        }
        .btn:hover { filter: brightness(1.18); transform: scale(1.015); }

        .btn-action {
            color: #000;
            border: none;
            padding: 8px 14px;
            border-radius: 7px;
            font-weight: bold;
            cursor: pointer;
            text-decoration: none;
            font-size: 0.85rem;
            text-align: center;
            display: inline-block;
            transition: 0.2s;
        }
        .btn-view { background: var(--cyan); box-shadow: 0 0 10px rgba(0,243,255,0.5); }
        .btn-down { background: var(--green); box-shadow: 0 0 10px rgba(0,255,102,0.5); }
        .btn-del  { background: #ff3b5c; color: #fff; box-shadow: 0 0 10px rgba(255,59,92,0.4); }
        .btn-action:hover { background: #fff; color: #000; box-shadow: 0 0 15px #fff; transform: scale(1.05); }

        .home-container { display: flex; gap: 50px; justify-content: center; align-items: center; flex-wrap: wrap; }
        .big-circle {
            width: 250px; height: 250px; border-radius: 50%;
            display: flex; flex-direction: column; justify-content: center; align-items: center;
            cursor: pointer; transition: 0.4s;
            background: rgba(10,10,15,0.85);
            border: 4px solid rgba(255,255,255,0.1);
            box-shadow: 0 0 30px rgba(0,0,0,0.5);
            backdrop-filter: blur(5px);
        }
        .big-circle h1 { font-size: 5rem; margin-bottom: 10px; text-shadow: 0 0 20px currentColor; }
        .big-circle h2 { font-size: 1.8rem; font-weight: 900; text-shadow: 0 0 10px currentColor; color: #fff; }
        .circle-receive:hover { border-color: var(--cyan); box-shadow: 0 0 50px var(--cyan); transform: scale(1.05); }
        .circle-receive:hover h2 { color: var(--cyan); }
        .circle-send:hover { border-color: var(--orange); box-shadow: 0 0 50px var(--orange); transform: scale(1.05); }
        .circle-send:hover h2 { color: var(--orange); }

        /* MODE TOGGLE PILLS */
        .mode-switch {
            display: grid;
            grid-template-columns: 1fr 1fr;
            gap: 10px;
            background: rgba(0,0,0,0.55);
            padding: 6px;
            border-radius: 12px;
            border: 1px solid rgba(255,255,255,0.08);
            margin-bottom: 16px;
        }
        .mode-btn {
            padding: 12px 10px;
            border: 2px solid transparent;
            border-radius: 9px;
            background: transparent;
            color: #aaa;
            font-weight: 800;
            cursor: pointer;
            transition: 0.25s;
            font-size: 0.9rem;
        }
        .mode-btn.active-temp {
            background: rgba(255,102,0,0.18);
            border-color: var(--orange);
            color: var(--orange);
            box-shadow: 0 0 15px rgba(255,102,0,0.3);
        }
        .mode-btn.active-perm {
            background: rgba(0,255,102,0.15);
            border-color: var(--green);
            color: var(--green);
            box-shadow: 0 0 15px rgba(0,255,102,0.3);
        }

        /* DROPZONE & INPUTS */
        .drop-zone {
            border: 2px dashed rgba(255,102,0,0.6);
            border-radius: 12px;
            padding: 24px 15px;
            text-align: center;
            cursor: pointer;
            background: rgba(255,255,255,0.02);
            transition: 0.25s;
            margin-bottom: 14px;
        }
        .drop-zone:hover, .drop-zone.dragover {
            border-color: var(--cyan);
            background: rgba(0,243,255,0.08);
            box-shadow: 0 0 20px rgba(0,243,255,0.2);
        }
        .neon-input {
            width: 100%;
            background: rgba(0,0,0,0.6);
            border: 1px solid rgba(255,255,255,0.15);
            color: #fff;
            border-radius: 10px;
            padding: 11px 13px;
            font-size: 0.95rem;
            outline: none;
            margin-bottom: 12px;
            transition: 0.2s;
        }
        .neon-input:focus {
            border-color: var(--cyan);
            box-shadow: 0 0 12px rgba(0,243,255,0.25);
        }
        .field-label {
            display: block;
            font-size: 0.78rem;
            text-transform: uppercase;
            letter-spacing: 1px;
            color: #aaa;
            margin-bottom: 5px;
            font-weight: 700;
        }

        /* QR FRAME SELECTOR */
        .frame-pills {
            display: flex;
            flex-wrap: wrap;
            gap: 8px;
            justify-content: center;
            margin: 14px 0;
        }
        .frame-pill {
            padding: 8px 13px;
            border-radius: 20px;
            border: 1px solid rgba(255,255,255,0.2);
            background: rgba(255,255,255,0.05);
            color: #ddd;
            cursor: pointer;
            font-size: 0.85rem;
            font-weight: 700;
            transition: 0.2s;
        }
        .frame-pill.active {
            background: linear-gradient(45deg, var(--cyan), var(--purple));
            color: #fff;
            border-color: transparent;
            box-shadow: 0 0 14px rgba(0,243,255,0.5);
            transform: scale(1.05);
        }
        #styled-qr-canvas {
            max-width: 100%;
            height: auto;
            border-radius: 14px;
            box-shadow: 0 10px 35px rgba(0,0,0,0.75);
            display: block;
            margin: 10px auto;
        }

        .progress-circle { width: 120px; height: 120px; border-radius: 50%; background: conic-gradient(var(--orange) 0%, #222 0%); display: flex; align-items: center; justify-content: center; margin: 20px auto; box-shadow: 0 0 15px rgba(255, 102, 0, 0.4); }
        .progress-circle-inner { width: 100px; height: 100px; border-radius: 50%; background: var(--bg); display: flex; align-items: center; justify-content: center; font-size: 1.8rem; font-weight: bold; color: var(--orange); text-shadow: 0 0 10px var(--orange); }

        .file-list-item {
            padding: 12px 14px;
            background: rgba(0,0,0,0.55);
            border-radius: 9px;
            margin-bottom: 10px;
            border-left: 4px solid var(--cyan);
            display: flex;
            justify-content: space-between;
            align-items: center;
            gap: 10px;
            position: relative;
            z-index: 2;
        }
        .badge {
            display: inline-block;
            padding: 3px 8px;
            border-radius: 6px;
            font-size: 0.72rem;
            font-weight: 800;
            text-transform: uppercase;
            letter-spacing: 0.5px;
        }
        .badge-perm { background: rgba(0,255,102,0.18); color: var(--green); border: 1px solid var(--green); }
        .badge-temp { background: rgba(255,102,0,0.18); color: var(--orange); border: 1px solid var(--orange); }

        @keyframes blink { 0% { opacity: 1; } 50% { opacity: 0.3; } 100% { opacity: 1; } }
        .blinking-text { animation: blink 1.5s infinite; color: var(--orange); text-align: center; margin-top: 15px; font-weight: bold; font-size: 1.1rem; }

        .modal-overlay { position: fixed; top: 0; left: 0; width: 100%; height: 100%; background: rgba(0,0,0,0.8); z-index: 1000; display: none; align-items: center; justify-content: center; backdrop-filter: blur(5px); }
        .modal-content { background: #111; padding: 36px; border-radius: 20px; border: 2px solid var(--cyan); text-align: center; box-shadow: 0 0 40px var(--cyan); animation: popIn 0.35s cubic-bezier(0.175, 0.885, 0.32, 1.275); max-width: 90%; }
        @keyframes popIn { 0% { transform: scale(0.6); opacity: 0; } 100% { transform: scale(1); opacity: 1; } }

        @media (max-width: 850px) { .grid-container { grid-template-columns: 1fr; } }
    </style>
</head>
<body>

    <div class="modal-overlay" id="success-modal">
        <div class="modal-content">
            <h1 style="font-size: 3.5rem; margin-bottom: 10px;">🚀</h1>
            <h2 id="modal-title" style="color: var(--cyan); margin-bottom: 10px;">QR Ready!</h2>
            <p id="modal-desc" style="color: #aaa;">Your styled QR vault is ready to scan.</p>
            <button class="btn" style="margin-top:20px; background:var(--cyan); color:#000;" onclick="document.getElementById('success-modal').style.display='none'">Awesome</button>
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
    <div id="receive-view" style="display:none; width:100%; max-width:1200px;">
        <button class="btn-action" style="background:#444; color:#fff; margin-bottom: 20px;" onclick="goHome()">🔙 MAIN MENU</button>
        <div class="grid-container">
            <div class="box box-cyan">
                <h2 style="color:var(--cyan); text-align:center;">SCAN TO SEND FILES TO LAPTOP</h2>
                <div class="pin-display" id="receive-pin" style="color:var(--cyan);">****</div>

                <div id="qr-receive-section" style="text-align:center; margin-top:15px;">
                    <img id="qr-receive-img" src="" width="190" style="border-radius:10px; box-shadow:0 0 20px var(--cyan);">

                    <div style="display:flex; gap:10px; justify-content:center; margin-top:15px;">
                        <button class="btn-action btn-down" onclick="downloadQR('qr-receive-img', 'Receive')">⬇️ SAVE</button>
                        <button class="btn-action btn-view" onclick="shareQR('qr-receive-img')">🔗 SHARE</button>
                    </div>
                </div>
            </div>

            <div style="display:flex; flex-direction:column; gap:20px;">
                <div class="box box-purple">
                    <div class="radar-scan-line"></div>
                    <h2 style="color:var(--purple)">📡 CONNECTED RADAR</h2>
                    <ul id="device-list" style="list-style:none; color:#ddd; font-size:1.1rem; position:relative; z-index:2;">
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

    <!-- ================= UPGRADED SEND VIEW ================= -->
    <div id="send-view" style="display:none; width:100%; max-width:1150px; margin:auto;">
        <button class="btn-action" style="background:#444; color:#fff; margin-bottom: 18px;" onclick="goHome()">🔙 MAIN MENU</button>

        <div class="grid-container">
            <!-- LEFT: CONTENT CREATOR (FILES + LINKS + MODE) -->
            <div class="box box-orange" id="send-creator-box">
                <h2 id="send-header-title" style="color:var(--orange); text-align:center;">📤 CREATE SHARE VAULT</h2>

                <!-- MODE SELECTOR -->
                <div class="mode-switch">
                    <button class="mode-btn active-temp" id="btn-mode-temp" onclick="setShareMode('temp')">⏱️ ONE-TIME (PIN + 60s)</button>
                    <button class="mode-btn" id="btn-mode-perm" onclick="setShareMode('permanent')">♾️ PERMANENT QR (FIXED)</button>
                </div>

                <p id="mode-helper-text" style="color:#aaa; font-size:0.84rem; text-align:center; margin-bottom:14px;">
                    Requires PIN on scan & auto-deletes after 60 seconds.
                </p>

                <!-- CUSTOM TITLE / GIFT TAG -->
                <label class="field-label">🏷️ QR Card Title / Gift Tag</label>
                <input type="text" id="qr-title-input" class="neon-input" placeholder="e.g., Surprise Gift 🎁 / Physics Notes / My Links" oninput="redrawStyledQR()">

                <!-- FILE DROP ZONE -->
                <label class="field-label">📁 Drop or Select Files (Optional)</label>
                <input type="file" id="share-input" multiple style="display:none;" onchange="handleSendFilesPicked(this.files)">
                <div class="drop-zone" id="send-drop-zone" onclick="document.getElementById('share-input').click()">
                    <div style="font-size:2.4rem;">📂</div>
                    <p style="color:#ddd; font-weight:600; margin-top:6px;">Drag & Drop Files Here or Click to Browse</p>
                    <p id="selected-files-summary" style="color:var(--cyan); font-size:0.85rem; margin-top:6px;"></p>
                </div>

                <!-- LINK PASTE & DROP SECTION -->
                <label class="field-label">🔗 Paste Links (One URL per line)</label>
                <textarea id="share-links-input" class="neon-input" rows="2" placeholder="https://youtube.com/...&#10;https://drive.google.com/..."></textarea>

                <!-- QUICK NOTE / MESSAGE -->
                <label class="field-label">📝 Secret Note / Message (Optional)</label>
                <textarea id="share-note-input" class="neon-input" rows="2" placeholder="Type any message, Wi-Fi password, or note..."></textarea>

                <!-- GENERATE BUTTON -->
                <button class="btn" id="generate-qr-btn" onclick="uploadToPhone()" style="background: linear-gradient(45deg, var(--orange), var(--pink)); font-size: 1.15rem; padding: 16px;">
                    🚀 GENERATE STYLED QR
                </button>

                <!-- PROGRESS -->
                <div id="processing-state" style="display:none; text-align:center; margin-top: 15px;">
                    <div class="blinking-text">⏳ PACKING YOUR VAULT...</div>
                    <div id="laptop-progress" class="progress-circle">
                        <div class="progress-circle-inner" id="laptop-progress-text">0%</div>
                    </div>
                </div>
            </div>

            <!-- RIGHT: STYLED QR STUDIO + SAVED PERMANENT VAULTS -->
            <div style="display:flex; flex-direction:column; gap:20px;">
                <div class="box box-cyan" id="qr-studio-box" style="text-align:center;">
                    <h2 style="color:var(--cyan);">🎨 STYLED QR STUDIO</h2>

                    <div id="qr-placeholder" style="padding: 40px 15px; color:#666; font-style:italic;">
                        Add files, links, or a note on the left and click <b>Generate Styled QR</b> to customize your Gift Wrap / Toffee / Neon QR!
                    </div>

                    <div id="qr-share-section" style="display:none;">
                        <div id="qr-mode-badge-wrap" style="margin-bottom:8px;"></div>

                        <div id="pin-wrapper" style="display:none;">
                            <div style="color:#aaa; font-size:0.82rem; text-transform:uppercase;">One-Time Security PIN</div>
                            <div class="pin-display" id="send-pin" style="color:var(--orange); margin:4px 0 8px;">****</div>
                        </div>

                        <!-- FRAME STYLE PICKER -->
                        <div class="frame-pills">
                            <button class="frame-pill active" data-frame="gift" onclick="selectFrame('gift', this)">🎁 Gift Wrap</button>
                            <button class="frame-pill" data-frame="toffee" onclick="selectFrame('toffee', this)">🍬 Toffee</button>
                            <button class="frame-pill" data-frame="cyber" onclick="selectFrame('cyber', this)">⚡ Cyber Neon</button>
                            <button class="frame-pill" data-frame="royal" onclick="selectFrame('royal', this)">👑 Royal Gold</button>
                            <button class="frame-pill" data-frame="polaroid" onclick="selectFrame('polaroid', this)">📸 Polaroid</button>
                        </div>

                        <!-- HIGH-RES CANVAS PREVIEW -->
                        <canvas id="styled-qr-canvas" width="600" height="720"></canvas>

                        <div style="display:flex; gap:10px; justify-content:center; flex-wrap:wrap; margin-top:16px;">
                            <button class="btn-action btn-down" style="padding:10px 16px;" onclick="downloadStyledQR()">⬇️ SAVE QR</button>
                            <button class="btn-action btn-view" style="padding:10px 16px;" onclick="shareStyledQR()">🔗 SHARE QR</button>
                            <button class="btn-action" style="background:var(--purple); color:#fff; padding:10px 16px;" onclick="copyCurrentVaultLink()">📋 COPY LINK</button>
                        </div>
                    </div>
                </div>

                <!-- PERMANENT VAULTS MANAGER -->
                <div class="box box-green">
                    <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:10px;">
                        <h2 style="color:var(--green); margin:0;">♾️ SAVED PERMANENT QRs</h2>
                        <button class="btn-action btn-view" style="padding:5px 10px; font-size:0.78rem;" onclick="loadPermanentVaults()">🔄 REFRESH</button>
                    </div>
                    <div id="permanent-vault-list" style="max-height:220px; overflow-y:auto; padding-right:4px;">
                        <p style="color:#666; font-style:italic; font-size:0.9rem;">No permanent QRs created yet.</p>
                    </div>
                </div>
            </div>
        </div>
    </div>

    <script>
        const socket = io();
        let currentShareMode = 'temp';
        let selectedFilesList = [];
        let activeQRImage = null;
        let activeQRFrame = 'gift';
        let activeQRUrl = '';
        let activeQRMode = 'temp';
        let activeQRTitle = 'SURPRISE DROP';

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
            const helper = document.getElementById('mode-helper-text');
            const box = document.getElementById('send-creator-box');
            const genBtn = document.getElementById('generate-qr-btn');
            const header = document.getElementById('send-header-title');

            if (mode === 'permanent') {
                btnTemp.className = 'mode-btn';
                btnPerm.className = 'mode-btn active-perm';
                helper.innerText = 'Content stays FIXED inside this QR forever. Scan anytime without PIN!';
                box.className = 'box box-green';
                header.style.color = 'var(--green)';
                genBtn.style.background = 'linear-gradient(45deg, #00c853, #00f3ff)';
                genBtn.style.color = '#000';
                genBtn.innerText = '♾️ GENERATE PERMANENT QR';
            } else {
                btnTemp.className = 'mode-btn active-temp';
                btnPerm.className = 'mode-btn';
                helper.innerText = 'Requires PIN on scan & auto-deletes after 60 seconds.';
                box.className = 'box box-orange';
                header.style.color = 'var(--orange)';
                genBtn.style.background = 'linear-gradient(45deg, var(--orange), var(--pink))';
                genBtn.style.color = '#fff';
                genBtn.innerText = '🚀 GENERATE ONE-TIME QR';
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
            if (selectedFilesList.length === 0) {
                summary.innerText = '';
            } else {
                const names = selectedFilesList.slice(0, 3).map(f => f.name).join(', ');
                const extra = selectedFilesList.length > 3 ? ` +${selectedFilesList.length - 3} more` : '';
                summary.innerText = `✅ ${selectedFilesList.length} file(s): ${names}${extra}`;
            }
        }

        function uploadToPhone() {
            const linksVal = document.getElementById('share-links-input').value.trim();
            const noteVal = document.getElementById('share-note-input').value.trim();
            const titleVal = document.getElementById('qr-title-input').value.trim();

            if (!selectedFilesList.length && !linksVal && !noteVal) {
                alert("Please drop/select a file, paste a link, or enter a note first!");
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
            fd.append('title', titleVal || (currentShareMode === 'permanent' ? 'Permanent Vault' : 'Quick Drop'));
            fd.append('links', linksVal);
            fd.append('note', noteVal);
            selectedFilesList.forEach(f => fd.append('files', f));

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
                    document.getElementById('share-note-input').value = '';

                    if (res.mode === 'permanent') {
                        loadPermanentVaults();
                        document.getElementById('modal-title').innerText = "♾️ Permanent QR Locked!";
                        document.getElementById('modal-desc').innerText = "Content is permanently fixed to this QR. Pick your favorite Gift/Toffee frame and save!";
                    } else {
                        document.getElementById('modal-title').innerText = "⏱️ One-Time QR Ready!";
                        document.getElementById('modal-desc').innerText = "Scan & enter PIN " + res.pin + " within 60 seconds.";
                        socket.emit('notify_upload');
                    }
                    document.getElementById('success-modal').style.display = 'flex';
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
            activeQRTitle = data.title || 'NEON VAULT';
            document.getElementById('qr-title-input').value = activeQRTitle;

            document.getElementById('qr-placeholder').style.display = 'none';
            document.getElementById('qr-share-section').style.display = 'block';

            const badgeWrap = document.getElementById('qr-mode-badge-wrap');
            const pinWrap = document.getElementById('pin-wrapper');

            if (data.mode === 'permanent') {
                badgeWrap.innerHTML = '<span class="badge badge-perm">♾️ PERMANENT FIXED QR — NO EXPIRY</span>';
                pinWrap.style.display = 'none';
            } else {
                badgeWrap.innerHTML = '<span class="badge badge-temp">⏱️ ONE-TIME QR — 60s AUTO-DESTRUCT</span>';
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

        // ============== CANVAS STYLED QR RENDERER ==============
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
            const label = (document.getElementById('qr-title-input').value.trim() || activeQRTitle || 'SCAN ME').slice(0, 26);

            if (activeQRFrame === 'toffee') {
                canvas.width = 760;
                canvas.height = 480;
                drawToffeeFrame(ctx, canvas.width, canvas.height, activeQRImage, label);
            } else {
                canvas.width = 600;
                canvas.height = 720;
                if (activeQRFrame === 'gift') drawGiftFrame(ctx, 600, 720, activeQRImage, label);
                else if (activeQRFrame === 'cyber') drawCyberFrame(ctx, 600, 720, activeQRImage, label);
                else if (activeQRFrame === 'royal') drawRoyalFrame(ctx, 600, 720, activeQRImage, label);
                else if (activeQRFrame === 'polaroid') drawPolaroidFrame(ctx, 600, 720, activeQRImage, label);
            }
        }

        // 1. GIFT WRAPPER FRAME
        function drawGiftFrame(ctx, W, H, qrImg, label) {
            // Rich festive gradient background
            const bg = ctx.createLinearGradient(0, 0, W, H);
            bg.addColorStop(0, '#c81d4e');
            bg.addColorStop(0.5, '#ff2a6d');
            bg.addColorStop(1, '#7b1fa2');
            ctx.fillStyle = bg;
            ctx.fillRect(0, 0, W, H);

            // Wrapping paper subtle diagonal pattern
            ctx.save();
            ctx.strokeStyle = 'rgba(255, 255, 255, 0.10)';
            ctx.lineWidth = 18;
            for (let i = -H; i < W + H; i += 55) {
                ctx.beginPath();
                ctx.moveTo(i, 0);
                ctx.lineTo(i + H, H);
                ctx.stroke();
            }
            ctx.restore();

            // Golden Satin Ribbon Cross
            const ribGradV = ctx.createLinearGradient(W/2 - 36, 0, W/2 + 36, 0);
            ribGradV.addColorStop(0, '#b8860b');
            ribGradV.addColorStop(0.5, '#ffe57f');
            ribGradV.addColorStop(1, '#b8860b');
            ctx.fillStyle = ribGradV;
            ctx.fillRect(W/2 - 34, 0, 68, H);

            const ribGradH = ctx.createLinearGradient(0, H/2 - 40, 0, H/2 + 40);
            ribGradH.addColorStop(0, '#b8860b');
            ribGradH.addColorStop(0.5, '#ffe57f');
            ribGradH.addColorStop(1, '#b8860b');
            ctx.fillStyle = ribGradH;
            ctx.fillRect(0, 315, W, 62);

            // Top 3D Gift Bow
            ctx.save();
            ctx.translate(W/2, 95);
            // Left bow loop
            ctx.beginPath();
            ctx.moveTo(0, 0);
            ctx.bezierCurveTo(-130, -90, -145, 55, 0, 15);
            ctx.fillStyle = '#ffd54f';
            ctx.fill();
            ctx.lineWidth = 5;
            ctx.strokeStyle = '#ffab00';
            ctx.stroke();

            // Right bow loop
            ctx.beginPath();
            ctx.moveTo(0, 0);
            ctx.bezierCurveTo(130, -90, 145, 55, 0, 15);
            ctx.fillStyle = '#ffd54f';
            ctx.fill();
            ctx.stroke();

            // Center knot
            drawRoundRect(ctx, -26, -20, 52, 46, 14);
            ctx.fillStyle = '#ffca28';
            ctx.fill();
            ctx.stroke();
            ctx.restore();

            // White QR Gift Card Box in center
            ctx.save();
            ctx.shadowColor = 'rgba(0,0,0,0.45)';
            ctx.shadowBlur = 28;
            ctx.shadowOffsetY = 12;
            drawRoundRect(ctx, 115, 165, 370, 370, 26);
            ctx.fillStyle = '#ffffff';
            ctx.fill();
            ctx.restore();

            ctx.lineWidth = 6;
            ctx.strokeStyle = '#ffd700';
            drawRoundRect(ctx, 115, 165, 370, 370, 26);
            ctx.stroke();

            ctx.drawImage(qrImg, 138, 188, 324, 324);

            // Hanging Gift Tag at bottom
            drawRoundRect(ctx, 75, 575, 450, 95, 20);
            ctx.fillStyle = 'rgba(15, 10, 25, 0.88)';
            ctx.fill();
            ctx.lineWidth = 3;
            ctx.strokeStyle = '#ffd700';
            ctx.stroke();

            ctx.fillStyle = '#ffd700';
            ctx.font = 'bold 18px Segoe UI, sans-serif';
            ctx.textAlign = 'center';
            ctx.fillText('🎁 OPEN YOUR GIFT — SCAN QR 🎁', W/2, 608);

            ctx.fillStyle = '#ffffff';
            ctx.font = '900 28px Segoe UI, sans-serif';
            ctx.fillText(label, W/2, 648);
        }

        // 2. TOFFEE / CANDY WRAPPER FRAME
        function drawToffeeFrame(ctx, W, H, qrImg, label) {
            // Dark glossy backdrop
            const bg = ctx.createRadialGradient(W/2, H/2, 60, W/2, H/2, 450);
            bg.addColorStop(0, '#1e0b36');
            bg.addColorStop(1, '#07040e');
            ctx.fillStyle = bg;
            ctx.fillRect(0, 0, W, H);

            // Sparkles
            const stars = [[60,70],[690,85],[95,410],[670,400],[380,28],[200,450],[560,445]];
            ctx.fillStyle = '#00f3ff';
            stars.forEach(([sx, sy]) => {
                ctx.beginPath();
                ctx.arc(sx, sy, 4, 0, Math.PI * 2);
                ctx.fill();
            });

            // Left & Right Twisted Candy Wrapper Ends (Serrated Zigzag)
            const candyGrad = ctx.createLinearGradient(0, 60, 0, H - 60);
            candyGrad.addColorStop(0, '#ff007f');
            candyGrad.addColorStop(0.5, '#ff8a00');
            candyGrad.addColorStop(1, '#ff007f');

            // Left tail
            ctx.beginPath();
            ctx.moveTo(155, 195);
            ctx.lineTo(35, 95);
            ctx.lineTo(55, 145);
            ctx.lineTo(25, 195);
            ctx.lineTo(55, 240);
            ctx.lineTo(25, 285);
            ctx.lineTo(55, 335);
            ctx.lineTo(35, 385);
            ctx.lineTo(155, 285);
            ctx.closePath();
            ctx.fillStyle = candyGrad;
            ctx.fill();
            ctx.lineWidth = 4;
            ctx.strokeStyle = '#ffd700';
            ctx.stroke();

            // Right tail
            ctx.beginPath();
            ctx.moveTo(W - 155, 195);
            ctx.lineTo(W - 35, 95);
            ctx.lineTo(W - 55, 145);
            ctx.lineTo(W - 25, 195);
            ctx.lineTo(W - 55, 240);
            ctx.lineTo(W - 25, 285);
            ctx.lineTo(W - 55, 335);
            ctx.lineTo(W - 35, 385);
            ctx.lineTo(W - 155, 285);
            ctx.closePath();
            ctx.fillStyle = candyGrad;
            ctx.fill();
            ctx.stroke();

            // Main Candy Pill Body
            ctx.save();
            ctx.shadowColor = 'rgba(255, 0, 127, 0.55)';
            ctx.shadowBlur = 30;
            drawRoundRect(ctx, 145, 50, W - 290, H - 100, 75);
            const bodyGrad = ctx.createLinearGradient(145, 50, W - 145, H - 50);
            bodyGrad.addColorStop(0, '#ff1e8e');
            bodyGrad.addColorStop(0.5, '#ff7b00');
            bodyGrad.addColorStop(1, '#9d00ff');
            ctx.fillStyle = bodyGrad;
            ctx.fill();
            ctx.restore();

            // Diagonal glossy candy stripes clipped inside body
            ctx.save();
            drawRoundRect(ctx, 145, 50, W - 290, H - 100, 75);
            ctx.clip();
            ctx.fillStyle = 'rgba(255,255,255,0.14)';
            for (let x = 80; x < W; x += 65) {
                ctx.beginPath();
                ctx.moveTo(x, 0);
                ctx.lineTo(x + 28, 0);
                ctx.lineTo(x - 100, H);
                ctx.lineTo(x - 128, H);
                ctx.closePath();
                ctx.fill();
            }
            ctx.restore();

            // Outer candy border
            drawRoundRect(ctx, 145, 50, W - 290, H - 100, 75);
            ctx.lineWidth = 6;
            ctx.strokeStyle = '#ffd700';
            ctx.stroke();

            // Crisp White QR Card inside Toffee
            drawRoundRect(ctx, 250, 78, 260, 260, 22);
            ctx.fillStyle = '#ffffff';
            ctx.fill();
            ctx.drawImage(qrImg, 266, 94, 228, 228);

            // Candy Label Banner
            drawRoundRect(ctx, 200, 354, 360, 52, 26);
            ctx.fillStyle = 'rgba(10, 5, 20, 0.85)';
            ctx.fill();
            ctx.fillStyle = '#fff';
            ctx.font = '900 22px Segoe UI, sans-serif';
            ctx.textAlign = 'center';
            ctx.fillText('🍬 ' + label + ' 🍬', W/2, 388);
        }

        // 3. CYBER NEON BOX FRAME
        function drawCyberFrame(ctx, W, H, qrImg, label) {
            const accent = activeQRMode === 'permanent' ? '#00ff66' : '#00f3ff';
            ctx.fillStyle = '#070712';
            ctx.fillRect(0, 0, W, H);

            // Subtle Grid
            ctx.strokeStyle = 'rgba(0, 243, 255, 0.08)';
            ctx.lineWidth = 1;
            for (let i = 0; i < W; i += 30) { ctx.beginPath(); ctx.moveTo(i, 0); ctx.lineTo(i, H); ctx.stroke(); }
            for (let j = 0; j < H; j += 30) { ctx.beginPath(); ctx.moveTo(0, j); ctx.lineTo(W, j); ctx.stroke(); }

            // Glowing Outer Frame
            ctx.save();
            ctx.shadowColor = accent;
            ctx.shadowBlur = 24;
            ctx.strokeStyle = accent;
            ctx.lineWidth = 5;
            drawRoundRect(ctx, 28, 28, W - 56, H - 56, 26);
            ctx.stroke();
            ctx.restore();

            // Header Title
            ctx.fillStyle = accent;
            ctx.font = '900 24px Segoe UI, sans-serif';
            ctx.textAlign = 'center';
            ctx.fillText(activeQRMode === 'permanent' ? '♾️ PERMANENT CYBER VAULT' : '⚡ NEON CLOUD VAULT', W/2, 85);

            // HUD Corner Brackets around QR
            const qx = 110, qy = 130, qs = 380;
            drawRoundRect(ctx, qx, qy, qs, qs, 20);
            ctx.fillStyle = '#ffffff';
            ctx.fill();
            ctx.drawImage(qrImg, qx + 22, qy + 22, qs - 44, qs - 44);

            // Neon corner brackets
            ctx.strokeStyle = '#ff007f';
            ctx.lineWidth = 7;
            const b = 36;
            const corners = [
                [qx - 14, qy - 14, 1, 1],
                [qx + qs + 14, qy - 14, -1, 1],
                [qx - 14, qy + qs + 14, 1, -1],
                [qx + qs + 14, qy + qs + 14, -1, -1]
            ];
            corners.forEach(([cx, cy, dx, dy]) => {
                ctx.beginPath();
                ctx.moveTo(cx + dx * b, cy);
                ctx.lineTo(cx, cy);
                ctx.lineTo(cx, cy + dy * b);
                ctx.stroke();
            });

            // Bottom Pill
            drawRoundRect(ctx, 80, 565, 440, 88, 18);
            ctx.fillStyle = 'rgba(255, 0, 127, 0.16)';
            ctx.fill();
            ctx.strokeStyle = '#ff007f';
            ctx.lineWidth = 3;
            ctx.stroke();

            ctx.fillStyle = '#ffffff';
            ctx.font = '900 28px Segoe UI, sans-serif';
            ctx.fillText(label, W/2, 608);
            ctx.fillStyle = accent;
            ctx.font = 'bold 16px Segoe UI, sans-serif';
            ctx.fillText('POINT CAMERA TO UNLOCK', W/2, 638);
        }

        // 4. ROYAL GOLD FRAME
        function drawRoyalFrame(ctx, W, H, qrImg, label) {
            const bg = ctx.createLinearGradient(0, 0, W, H);
            bg.addColorStop(0, '#0f0c14');
            bg.addColorStop(1, '#1c1508');
            ctx.fillStyle = bg;
            ctx.fillRect(0, 0, W, H);

            // Double Gold Ornamental Border
            const gold = ctx.createLinearGradient(0, 0, W, H);
            gold.addColorStop(0, '#bf953f');
            gold.addColorStop(0.45, '#fcf6ba');
            gold.addColorStop(0.75, '#b38728');
            gold.addColorStop(1, '#fbf5b7');

            ctx.strokeStyle = gold;
            ctx.lineWidth = 8;
            drawRoundRect(ctx, 25, 25, W - 50, H - 50, 20);
            ctx.stroke();

            ctx.lineWidth = 2;
            drawRoundRect(ctx, 42, 42, W - 84, H - 84, 14);
            ctx.stroke();

            ctx.fillStyle = gold;
            ctx.font = 'bold 34px Georgia, serif';
            ctx.textAlign = 'center';
            ctx.fillText('👑 VIP VAULT 👑', W/2, 102);

            drawRoundRect(ctx, 115, 138, 370, 370, 18);
            ctx.fillStyle = '#ffffff';
            ctx.fill();
            ctx.lineWidth = 5;
            ctx.strokeStyle = gold;
            ctx.stroke();

            ctx.drawImage(qrImg, 137, 160, 326, 326);

            ctx.fillStyle = '#fcf6ba';
            ctx.font = 'bold 30px Georgia, serif';
            ctx.fillText(label, W/2, 580);

            ctx.fillStyle = '#bf953f';
            ctx.font = '600 17px Segoe UI, sans-serif';
            ctx.fillText('✦ SCAN TO ACCESS EXCLUSIVE CONTENT ✦', W/2, 625);
        }

        // 5. POLAROID FRAME
        function drawPolaroidFrame(ctx, W, H, qrImg, label) {
            const bg = ctx.createLinearGradient(0, 0, W, H);
            bg.addColorStop(0, '#141e30');
            bg.addColorStop(1, '#243b55');
            ctx.fillStyle = bg;
            ctx.fillRect(0, 0, W, H);

            ctx.save();
            ctx.shadowColor = 'rgba(0,0,0,0.55)';
            ctx.shadowBlur = 35;
            ctx.shadowOffsetY = 16;
            drawRoundRect(ctx, 55, 50, 490, 620, 14);
            ctx.fillStyle = '#fafafa';
            ctx.fill();
            ctx.restore();

            // Inner dark border
            ctx.fillStyle = '#111';
            ctx.fillRect(85, 80, 430, 430);
            ctx.fillStyle = '#ffffff';
            ctx.fillRect(92, 87, 416, 416);

            ctx.drawImage(qrImg, 110, 105, 380, 380);

            // Polaroid Caption
            ctx.fillStyle = '#1a1a2e';
            ctx.font = 'italic bold 32px Georgia, serif';
            ctx.textAlign = 'center';
            ctx.fillText(label, W/2, 580);

            ctx.fillStyle = '#666';
            ctx.font = 'bold 15px Segoe UI, sans-serif';
            ctx.fillText('📸 SCAN WITH YOUR PHONE CAMERA', W/2, 622);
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
                        await navigator.share({ title: activeQRTitle, text: 'Scan this QR!', files: [file] });
                    } else if (navigator.share) {
                        await navigator.share({ title: activeQRTitle, url: activeQRUrl });
                    } else {
                        copyCurrentVaultLink();
                    }
                } catch (err) {
                    console.log('Share cancelled');
                }
            }, 'image/png');
        }

        function copyCurrentVaultLink() {
            if (!activeQRUrl) return;
            navigator.clipboard.writeText(activeQRUrl).then(() => {
                alert("Link Copied! 📋\n" + activeQRUrl);
            });
        }

        // ============== PERMANENT VAULTS LIST ==============
        function loadPermanentVaults() {
            fetch('/api/list_permanent')
            .then(r => r.json())
            .then(data => {
                const container = document.getElementById('permanent-vault-list');
                if (!data.vaults || data.vaults.length === 0) {
                    container.innerHTML = '<p style="color:#666; font-style:italic; font-size:0.9rem;">No permanent QRs created yet.</p>';
                    return;
                }
                container.innerHTML = '';
                data.vaults.forEach(v => {
                    const meta = [];
                    if (v.file_count) meta.push(`📁 ${v.file_count}`);
                    if (v.link_count) meta.push(`🔗 ${v.link_count}`);
                    if (v.has_note) meta.push(`📝 Note`);
                    container.innerHTML += `
                    <div class="file-list-item" style="border-left-color:var(--green);">
                        <div style="overflow:hidden;">
                            <div style="font-weight:bold; color:#fff; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;">${escapeHtml(v.title)}</div>
                            <div style="font-size:0.78rem; color:#888; margin-top:3px;">${meta.join(' • ') || 'Empty'} • ID: ${v.id}</div>
                        </div>
                        <div style="display:flex; gap:6px; flex-shrink:0;">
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
                    document.getElementById('qr-studio-box').scrollIntoView({ behavior: 'smooth' });
                }
            });
        }

        function deletePermVault(vaultId) {
            if (!confirm("Delete this permanent QR vault forever?")) return;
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
    <!-- ================= PHONE LOGIN / PIN PAGE (SAME AS BEFORE + LINKS SUPPORT) ================= -->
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
                const hasContent = (data.files && data.files.length) || (data.links && data.links.length) || data.note;
                if (!hasContent) {
                    list.innerHTML = '<p style="color:#555; text-align:center;">Empty or expired...</p>';
                    return;
                }
                list.innerHTML = '';

                if (data.note) {
                    list.innerHTML += `
                    <div class="file-list-item" style="border-left-color:var(--purple); flex-direction:column; align-items:flex-start;">
                        <div style="font-size:0.75rem; color:var(--purple); font-weight:bold;">📝 NOTE</div>
                        <div style="white-space:pre-wrap; word-break:break-word; color:#eee; margin:4px 0;">${escapeHtml(data.note)}</div>
                    </div>`;
                }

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
    <!-- ================= PERMANENT FIXED QR CONTENT VIEW (NO EXPIRY, NO PIN) ================= -->
    <div style="width:100%; max-width:520px; margin:20px auto;">
        <div class="box box-green">
            <div style="text-align:center; margin-bottom:18px;">
                <span class="badge badge-perm">♾️ PERMANENT VAULT</span>
                <h1 style="color:#fff; font-size:1.7rem; margin-top:10px; text-shadow:0 0 15px var(--green);">{{ vault.title }}</h1>
            </div>

            {% if vault.note %}
            <div style="background:rgba(157,0,255,0.12); border:1px solid var(--purple); border-radius:12px; padding:14px; margin-bottom:16px;">
                <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:6px;">
                    <span style="color:var(--purple); font-weight:800; font-size:0.8rem;">📝 MESSAGE / NOTE</span>
                    <button class="btn-action btn-view" style="padding:4px 10px; font-size:0.75rem;" onclick="copyText(document.getElementById('perm-note').innerText)">COPY</button>
                </div>
                <div id="perm-note" style="white-space:pre-wrap; word-break:break-word; color:#f1f1f1; font-size:0.95rem;">{{ vault.note }}</div>
            </div>
            {% endif %}

            {% if vault.links %}
            <h2 style="color:var(--cyan); font-size:0.95rem; margin-bottom:10px;">🔗 SHARED LINKS</h2>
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
            <h2 style="color:var(--green); font-size:0.95rem; margin:16px 0 10px;">📁 ATTACHED FILES</h2>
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
    <div class="box box-pink" style="text-align:center; max-width:420px; width:100%;">
        <h1 style="font-size:3.5rem;">🚫</h1>
        <h2 style="color:var(--pink); margin-top:10px;">VAULT NOT FOUND</h2>
        <p style="color:#aaa; margin-top:8px;">This permanent QR vault may have been deleted by the owner.</p>
    </div>
    {% endif %}
</body>
</html>
"""

if __name__ == '__main__':
    port = int(os.environ.get("PORT", 5000))
    socketio.run(app, host='0.0.0.0', port=port, debug=False)
