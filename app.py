import os, json, secrets, subprocess, threading, time
from pathlib import Path
from functools import wraps
from flask import Flask, request, redirect, url_for, session, flash, render_template_string
from werkzeug.utils import secure_filename
from site_config import SITE_NAME, HEADER_TEXT, SUBTITLE, SITE_DESCRIPTION, DASHBOARD_TITLE, UPLOAD_TITLE, PLAYLIST_TITLE, YOUTUBE_SETTINGS_TITLE, FOOTER_TEXT

DATA = Path(os.getenv('DATA_DIR', './data')).expanduser(); DATA.mkdir(parents=True, exist_ok=True)
VIDEO_DIR = DATA / 'web_videos'; VIDEO_DIR.mkdir(exist_ok=True)
PLAYLIST = DATA / 'web_playlist.json'; KEY_FILE = DATA / '.web_stream_key'; META_FILE = DATA / 'web_metadata.json'; LOG_FILE = DATA / 'web_ffmpeg.log'; API_FILE = DATA / 'api_config.json'
MAX_BYTES = 2_000_000_000
app = Flask(__name__); app.secret_key = os.getenv('WEB_SECRET', secrets.token_hex(32))
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE='Lax', SESSION_COOKIE_SECURE=os.getenv('COOKIE_SECURE', '1') == '1')
app.config['MAX_CONTENT_LENGTH'] = MAX_BYTES + 20*1024*1024
ADMIN_TOKEN = os.getenv('ADMIN_API_TOKEN', '')
RTMP = 'rtmp://a.rtmp.youtube.com/live2/'
lock = threading.RLock(); process = None; worker = None; stop_event = threading.Event(); status = 'Stopped'

HTML = '''<!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1"><title>{{ site_name }}</title><style>
*{box-sizing:border-box}body{margin:0;background:#0c1020;color:#f4f5ff;font:15px Arial}header{padding:22px;background:linear-gradient(120deg,#171c39,#33205c);border-bottom:1px solid #34395d}h1{margin:0;font-size:24px}small{color:#b7bddb}.wrap{max-width:850px;margin:22px auto;padding:0 14px}.card{background:#171d33;border:1px solid #303957;border-radius:15px;padding:18px;margin:14px 0}.row{display:flex;gap:10px;flex-wrap:wrap;align-items:center}.btn{border:0;border-radius:9px;padding:11px 16px;background:#6956e8;color:white;font-weight:bold;cursor:pointer}.danger{background:#c43e58}.green{background:#16875d}input,textarea{width:100%;padding:12px;border-radius:8px;border:1px solid #46506f;background:#0e1428;color:white;margin:7px 0 12px}label{font-weight:bold}.muted{color:#aeb6d5}.item{padding:10px;border-bottom:1px solid #303957}.pill{background:#283c36;color:#8bf0bd;padding:6px 10px;border-radius:20px}.warning{color:#ffd58b}a{color:#b9b1ff}</style></head><body><header><div class="wrap"><h1>⚡ {{ header_text }}</h1><small>{{ subtitle }}</small><p style="margin:10px 0 0;color:#d6daf0">{{ site_description }}</p></div></header><main class="wrap">{% with messages=get_flashed_messages() %}{% for m in messages %}<div class="card">{{m}}</div>{% endfor %}{% endwith %}
<div class="card"><div class="row"><h2 style="margin:0">{{ dashboard_title }}</h2><span class="pill">{{status}}</span><span class="muted">{{count}} / 40 videos</span></div><p class="muted">Stream status: {{status}}</p>{% if is_admin %}<form method="post" action="/start" class="row"><button class="btn green">▶ START LIVE</button></form><form method="post" action="/stop" style="margin-top:9px"><button class="btn danger">■ STOP LIVE</button></form>{% else %}<p class="muted">Public dashboard · Live controls are restricted to the administrator.</p>{% endif %}</div>
{% if is_admin %}<div class="card"><h2>{{ upload_title }}</h2><p class="muted">MP4, MOV, MKV, WEBM · max 2,000 MB per file. Hosting provider limits still apply.</p><form method="post" action="/upload" enctype="multipart/form-data"><input type="file" name="videos" accept="video/*" multiple required><button class="btn">Upload to playlist</button></form></div>{% endif %}
<div class="card"><h2>{{ playlist_title }}</h2>{% for v in videos %}<div class="item">{{loop.index}}. {{v}}{% if is_admin %} <form method="post" action="/delete/{{loop.index0}}" style="display:inline"><button class="btn danger" style="padding:6px 9px">Remove</button></form>{% endif %}</div>{% else %}<p class="muted">Playlist is empty.</p>{% endfor %}{% if is_admin %}<form method="post" action="/clear" style="margin-top:12px"><button class="btn danger">Clear playlist</button></form>{% endif %}</div>
{% if is_admin %}<div class="card"><h2>{{ youtube_settings_title }}</h2><form method="post" action="/settings"><label>Stream Key</label><input type="password" name="stream_key" placeholder="Paste YouTube stream key to save"><label>Live title</label><input name="title" value="{{meta.title}}"><label>Description</label><textarea name="description" rows="4">{{meta.description}}</textarea><label>Tags (comma separated)</label><input name="tags" value="{{meta.tags}}"><button class="btn">Save settings</button></form><p class="warning">Manual Stream Key mode does not automatically update YouTube title/description/thumbnail. Set those in YouTube Studio.</p></div><div class="card"><h2>FFmpeg log (admin only)</h2><pre style="white-space:pre-wrap;overflow-wrap:anywhere;color:#bfc8e8">{{log}}</pre></div><div class="card"><h2>API Connections</h2><p class="muted">API key is stored on the server and never shown after saving.</p><form method="post" action="/api/save"><label>API Name</label><input name="api_name" maxlength="60" value="{{ api.name }}" placeholder="My API"><label>API URL (HTTPS)</label><input name="api_url" type="url" value="{{ api.url }}" placeholder="https://example.com/api/status"><label>API Key / Bearer Token (optional)</label><input name="api_key" type="password" placeholder="Leave blank to keep saved key"><button class="btn">Save API Settings</button></form><div class="row" style="margin-top:12px"><form method="post" action="/api/test"><button class="btn green">Test API Connection</button></form><form method="post" action="/api/remove"><button class="btn danger">Remove API</button></form></div><p class="muted">Configured: {{ 'Yes' if api.url else 'No' }} · Key: {{ 'Saved' if api.has_key else 'Not set' }}</p></div><div class="card"><form method="post" action="/admin/lock"><button class="btn danger">Exit Admin Mode</button></form></div>{% endif %}<p class="muted">{{ footer_text }}</p><p class="muted">Public dashboard. Keep admin token, Stream Key and API credentials private.</p></main></body></html>'''
def admin_required(f):
 @wraps(f)
 def w(*a,**k):
  if not session.get('is_admin'):
   flash('Administrator controls are locked. Unlock with the admin token.'); return redirect('/')
  return f(*a,**k)
 return w

@app.post('/admin/unlock')
def admin_unlock():
 token=request.form.get('admin_token','')
 if not ADMIN_TOKEN:
  flash('ADMIN_API_TOKEN is not configured in Render Environment.'); return redirect('/')
 if secrets.compare_digest(token, ADMIN_TOKEN):
  session.clear(); session['is_admin']=True; flash('Admin controls unlocked.'); return redirect('/')
 flash('Invalid admin token.'); return redirect('/')

@app.post('/admin/lock')
def admin_lock():
 session.clear(); flash('Admin controls locked.'); return redirect('/')

@app.get('/')
def home():
 meta=metadata(); return render_template_string(HTML,status=status,count=len(playlist()),videos=[Path(x).name for x in playlist()],meta=meta,log=LOG_FILE.read_text(errors='replace')[-5000:] if LOG_FILE.exists() else 'No log yet.',site_name=SITE_NAME,header_text=HEADER_TEXT,subtitle=SUBTITLE,site_description=SITE_DESCRIPTION,dashboard_title=DASHBOARD_TITLE,upload_title=UPLOAD_TITLE,playlist_title=PLAYLIST_TITLE,youtube_settings_title=YOUTUBE_SETTINGS_TITLE,footer_text=FOOTER_TEXT,api=api_config(),is_admin=bool(session.get('is_admin')))
@app.post('/settings')
@admin_required
def settings():
 key=request.form.get('stream_key','').strip()
 if key: KEY_FILE.write_text(key); KEY_FILE.chmod(0o600)
 m={'title':request.form.get('title','')[:100],'description':request.form.get('description','')[:5000],'tags':request.form.get('tags','')[:500]}; META_FILE.write_text(json.dumps(m,indent=2)); flash('Settings saved.'); return redirect('/')
@app.post('/upload')
@admin_required
def upload():
 files=request.files.getlist('videos'); items=playlist()
 for f in files:
  if not f or not f.filename: continue
  name=secure_filename(f.filename); ext=Path(name).suffix.lower()
  if ext not in {'.mp4','.mov','.mkv','.webm','.m4v'}: continue
  if len(items)>=40: break
  dest=VIDEO_DIR/(str(int(time.time()*1000))+'_'+name); f.save(dest)
  if dest.stat().st_size>MAX_BYTES: dest.unlink(missing_ok=True); continue
  items.append(str(dest))
 save(items); flash(f'Uploaded. Playlist: {len(items)}/40'); return redirect('/')
@app.post('/delete/<int:i>')
@admin_required
def delete(i):
 if status!='Stopped': flash('Stop the stream before editing playlist.'); return redirect('/')
 items=playlist()
 if 0<=i<len(items): Path(items.pop(i)).unlink(missing_ok=True); save(items)
 return redirect('/')
@app.post('/clear')
@admin_required
def clear():
 if status!='Stopped': flash('Stop stream first.'); return redirect('/')
 for p in playlist(): Path(p).unlink(missing_ok=True)
 save([]); return redirect('/')
@app.post('/start')
@admin_required
def start():
 global worker,status
 with lock:
  if worker and worker.is_alive(): flash('Stream already running.'); return redirect('/')
  files=playlist(); key=KEY_FILE.read_text().strip() if KEY_FILE.exists() else ''
  if not files or not key: flash('Add videos and save Stream Key first.'); return redirect('/')
  if not __import__('shutil').which('ffmpeg'): flash('FFmpeg is missing from hosting image.'); return redirect('/')
  stop_event.clear(); status='Starting'; worker=threading.Thread(target=run_loop,args=(files,key),daemon=True); worker.start()
 flash('Stream process started. Confirm LIVE preview in YouTube Studio.'); return redirect('/')
@app.post('/stop')
@admin_required
def stop():
 stop_event.set(); flash('Stop requested.'); return redirect('/')


def api_config():
 try:
  data=json.loads(API_FILE.read_text())
  return {'name':data.get('name',''),'url':data.get('url',''),'key':data.get('key',''),'has_key':bool(data.get('key'))}
 except Exception:
  return {'name':'','url':'','key':'','has_key':False}

@app.post('/api/save')
@admin_required
def api_save():
 from urllib.parse import urlparse
 old=api_config(); name=request.form.get('api_name','').strip()[:60]; url=request.form.get('api_url','').strip(); key=request.form.get('api_key','').strip() or old.get('key','')
 parsed=urlparse(url) if url else None
 if url and (parsed.scheme!='https' or not parsed.hostname):
  flash('API URL must be a valid HTTPS URL.'); return redirect('/')
 API_FILE.write_text(json.dumps({'name':name,'url':url,'key':key},indent=2)); API_FILE.chmod(0o600)
 flash('API settings saved securely.'); return redirect('/')

@app.post('/api/test')
@admin_required
def api_test():
 import urllib.request, urllib.error
 cfg=api_config(); url=cfg.get('url','')
 if not url: flash('Save an API URL first.'); return redirect('/')
 try:
  headers={'Accept':'application/json'}
  if cfg.get('key'): headers['Authorization']='Bearer '+cfg['key']
  req=urllib.request.Request(url,headers=headers,method='GET')
  with urllib.request.urlopen(req,timeout=12) as response:
   flash('API reachable. HTTP '+str(response.status)+'.')
 except urllib.error.HTTPError as e:
  flash('API replied with HTTP '+str(e.code)+' (connection reached; check API auth/path).')
 except Exception as e:
  flash('API connection failed: '+str(e)[:180])
 return redirect('/')

@app.post('/api/remove')
@admin_required
def api_remove():
 API_FILE.unlink(missing_ok=True); flash('API settings removed.'); return redirect('/')

@app.errorhandler(413)
def too_large(e): return 'Upload exceeds the configured 2GB file limit or hosting request limit.',413
if __name__=='__main__': app.run(host='0.0.0.0',port=int(os.getenv('PORT','10000')))
