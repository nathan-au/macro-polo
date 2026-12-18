import hmac
import json
import os
import secrets
import subprocess
import time
import urllib.request
from pathlib import Path

import yaml
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse

BASE = Path(__file__).parent
ENV_FILE = BASE / ".env"

app = FastAPI()
MAX_ACTIONS = 8  # the UI is a fixed 2x4 grid


def load_token():
    # Read TOKEN=... from .env; generate and save one if missing or empty.
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text().splitlines():
            key, sep, value = line.partition("=")
            if sep and key.strip() == "TOKEN" and value.strip().strip("\"'"):
                return value.strip().strip("\"'")
    t = secrets.token_urlsafe(24)
    with ENV_FILE.open("a") as f:
        f.write(f"TOKEN={t}\n")
    ENV_FILE.chmod(0o600)
    return t


TOKEN = load_token()


def load_actions():
    # Re-read each time so editing actions.yaml needs no restart.
    return yaml.safe_load((BASE / "actions.yaml").read_text()) or []


def authed(request: Request) -> bool:
    supplied = (
        request.headers.get("x-token")
        or request.query_params.get("token")
        or ""
    )
    return hmac.compare_digest(supplied, TOKEN)


@app.middleware("http")
async def require_token(request: Request, call_next):
    if not authed(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    return await call_next(request)


@app.get("/", response_class=HTMLResponse)
def index():
    html = (BASE / "static" / "index.html").read_text()
    return html.replace("__TOKEN__", TOKEN)


@app.get("/manifest.json")
def manifest():
    return {
        "name": "Macro Pad",
        "short_name": "Macros",
        "start_url": "/?token=" + TOKEN,
        "display": "standalone",
        "background_color": "#111111",
        "theme_color": "#111111",
        "icons": [],
    }


@app.get("/api/actions")
def list_actions():
    return [
        {
            "id": a["id"],
            "label": a.get("label", a["id"]),
            "icon": a.get("icon", "play.fill"),
        }
        for a in load_actions()[:MAX_ACTIONS]
    ]


USAGE_TTL = 60  # seconds; keeps us from hammering the usage endpoint
_usage_cache = {"at": 0.0, "data": None}


def fetch_usage():
    # Plan limits come from Anthropic's (undocumented) OAuth usage endpoint, using the
    # token Claude Code stores in the macOS keychain. Claude Code refreshes that token
    # whenever it runs; we only read it.
    raw = subprocess.run(
        ["security", "find-generic-password", "-s", "Claude Code-credentials", "-w"],
        capture_output=True, text=True, timeout=5, check=True,
    ).stdout
    oauth = json.loads(raw)["claudeAiOauth"]
    if oauth.get("expiresAt", 0) / 1000 < time.time():
        raise RuntimeError("login expired; run claude once")
    req = urllib.request.Request(
        "https://api.anthropic.com/api/oauth/usage",
        headers={
            "Authorization": "Bearer " + oauth["accessToken"],
            "anthropic-beta": "oauth-2025-04-20",
            "User-Agent": "macro-polo",
        },
    )
    d = json.load(urllib.request.urlopen(req, timeout=10))
    out = {}
    for key, name in (("five_hour", "session"), ("seven_day", "week")):
        w = d.get(key)
        if w:
            out[name] = {"percent": w.get("utilization_precise", w.get("utilization")),
                         "resets_at": w.get("resets_at")}
    return out


@app.get("/api/usage")
def usage():
    now = time.time()
    if _usage_cache["data"] is None or now - _usage_cache["at"] > USAGE_TTL:
        try:
            _usage_cache["data"] = fetch_usage()
            _usage_cache["at"] = now
        except Exception as e:
            if _usage_cache["data"] is None:
                raise HTTPException(503, "usage unavailable: %s" % e)
            # fall through and serve the stale value
    return _usage_cache["data"]


@app.post("/run/{action_id}")
def run_action(action_id: str):
    action = next((a for a in load_actions() if a.get("id") == action_id), None)
    if action is None:
        raise HTTPException(404, "unknown action")
    kind = action.get("type")
    try:
        if kind == "shell":
            subprocess.Popen(
                action["command"], shell=True,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, start_new_session=True,
            )
        elif kind == "applescript":
            subprocess.Popen(
                ["osascript", "-e", action["script"]],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, start_new_session=True,
            )
        else:
            raise HTTPException(400, "unknown action type")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, "failed to start: %s" % e)
    return {"status": "started"}
