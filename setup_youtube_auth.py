import os
from pathlib import Path
from google_auth_oauthlib.flow import InstalledAppFlow

CLIENT = Path(os.getenv("YOUTUBE_CREDENTIALS_FILE", "credentials.json")).expanduser()
DATA = Path(os.getenv("DATA_DIR", "data")).expanduser()
TOKEN = DATA / "youtube_token.json"
SCOPES = ["https://www.googleapis.com/auth/youtube"]

if not CLIENT.exists():
    raise SystemExit(f"OAuth client file नहीं मिली: {CLIENT}")
DATA.mkdir(parents=True, exist_ok=True)
flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT), SCOPES)
creds = flow.run_local_server(host="127.0.0.1", port=8765, open_browser=False)
TOKEN.write_text(creds.to_json(), encoding="utf-8")
try:
    TOKEN.chmod(0o600)
except OSError:
    pass
print(f"YouTube OAuth सफल। {TOKEN} बन गई। इसे निजी रखें।")
