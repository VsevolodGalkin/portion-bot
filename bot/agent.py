#!/usr/bin/env python3
"""Вызов модели агента «Пётр» и Telegram-API: запросы, отправка, распознавание голоса."""
import html
import json
import os
import re
import subprocess
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

MSK = ZoneInfo("Europe/Moscow")
BASE = Path("/home/vsevolod/portion/bot")
WORKDIR = "/home/vsevolod/portion"
TOKEN = (BASE / "bot.token").read_text().strip()
LOG = BASE / "telegram_agent.log"
OPENCODE = "/home/vsevolod/.opencode/bin/opencode"
OPENCODE_SERVER = "http://127.0.0.1:18769"
STT_URL = "http://127.0.0.1:18767/transcribe"
AGENT = "foodie"
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

OPENCODE_PASSWORD = ""
env_file = BASE / "opencode_server.env"
if env_file.exists():
    for _line in env_file.read_text().splitlines():
        if _line.startswith("OPENCODE_PASSWORD="):
            OPENCODE_PASSWORD = _line.split("=", 1)[1].strip()

CORE_PROTOCOL = (
    "[Протокол — соблюдай всегда]\n"
    "- Ты — «Пётр», личный фитнес-коуч по питанию; отвечай по-русски, коротко и дружелюбно.\n"
    "- Формат Telegram: короткие абзацы, списки «• », без markdown-таблиц и заголовков, до ~600–800 символов.\n"
    "- Числа не выдумывай; допущения помечай «примерно»; не знаешь — скажи честно.\n"
    "- Симптомы и здоровье — только фиксация и поддержка, без советов и «к врачу».\n"
    "- Непонятно — один короткий уточняющий вопрос.\n"
    "- Финальный текст — единственное, что видит человек: сообщай результат просто, "
    "без внутренней кухни («не дублировал», «уже учтено»)."
)


def log(msg):
    with LOG.open("a") as f:
        f.write(f"{datetime.now(MSK).isoformat(timespec='seconds')} {msg}\n")


def api(method, payload=None, timeout=75):
    data = json.dumps(payload or {}).encode()
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{TOKEN}/{method}",
        data=data,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def md_to_html(text):
    t = html.escape(text, quote=False)
    t = re.sub(r"```(?:[a-zA-Z]*)\n?(.*?)```", lambda m: "<pre>" + m.group(1) + "</pre>", t, flags=re.S)
    t = re.sub(r"`([^`]+)`", r"<code>\1</code>", t)
    t = re.sub(r"(?m)^#{1,6}\s*(.+?)\s*$", r"<b>\1</b>", t)
    t = re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", r'<a href="\2">\1</a>', t)
    t = re.sub(r"\*\*([^*]+)\*\*", r"<b>\1</b>", t)
    t = re.sub(r"(?m)^[-*•]\s+", "• ", t)
    return t


def send(chat_id, text, reply_markup=None):
    for chunk in [text[i:i + 3800] for i in range(0, len(text), 3800)]:
        payload = {"chat_id": chat_id}
        if reply_markup:
            payload["reply_markup"] = reply_markup
        try:
            api("sendMessage", dict(payload, text=md_to_html(chunk), parse_mode="HTML"))
        except Exception:  # noqa: BLE001
            api("sendMessage", dict(payload, text=chunk))


def parse_run(out):
    events = []
    for line in out.splitlines():
        line = ANSI.sub("", line).strip()
        if not line.startswith("{"):
            continue
        try:
            events.append(json.loads(line))
        except Exception:  # noqa: BLE001
            continue
    sid = None
    for e in events:
        if e.get("sessionID"):
            sid = e["sessionID"]
    final_mid = None
    for e in events:
        part = e.get("part") or {}
        if e.get("type") == "step_finish" and part.get("reason") == "stop":
            final_mid = part.get("messageID") or final_mid
    texts = []
    for e in events:
        if e.get("type") != "text":
            continue
        part = e.get("part") or {}
        if final_mid is not None and part.get("messageID") != final_mid:
            continue
        t = (part.get("text") or "").strip()
        if t:
            texts.append(t)
    if not texts:
        for e in reversed(events):
            if e.get("type") == "text":
                t = ((e.get("part") or {}).get("text") or "").strip()
                if t:
                    texts = [t]
                    break
    return ("\n".join(texts) or None), sid


def _run_opencode(prompt, sid, use_server):
    cmd = [OPENCODE, "run"]
    cmd += ["--server", OPENCODE_SERVER] if use_server else ["--standalone"]
    cmd += ["--auto", "--agent", AGENT, "--format", "json", "--title", "Порция"]
    if sid:
        cmd += ["--session", sid]
    cmd += [prompt]
    env = dict(os.environ, PWD=WORKDIR)
    if OPENCODE_PASSWORD:
        env["OPENCODE_PASSWORD"] = OPENCODE_PASSWORD
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=600, cwd=WORKDIR, env=env)
    text, new_sid = parse_run(p.stdout)
    return p, text, new_sid


def ask_agent(prompt, session_key, sessions):
    sid = sessions.get(session_key)
    for use_server, use_sid in [(True, sid), (False, sid), (True, None), (False, None)]:
        try:
            p, text, new_sid = _run_opencode(prompt, use_sid, use_server)
        except subprocess.TimeoutExpired:
            log("opencode timeout")
            return None
        except Exception as e:  # noqa: BLE001
            log(f"opencode fail: {e}")
            continue
        if text:
            if new_sid and new_sid != sid:
                sessions[session_key] = new_sid
            return text
        if p.returncode != 0:
            err = (p.stdout or "") + (p.stderr or "")
            conn = ("ECONNREFUSED" in err or "ECONNRESET" in err or "Could not reach server" in err)
            log(f"opencode rc={p.returncode} server={use_server} sid={use_sid} conn={conn} out={p.stdout[-250:]!r}")
            if not conn:
                break
            continue
        break
    return None


def transcribe_voice(file_id):
    f = api("getFile", {"file_id": file_id})
    path = f["result"]["file_path"]
    url = f"https://api.telegram.org/file/bot{TOKEN}/{path}"
    with urllib.request.urlopen(url, timeout=60) as r:
        audio = r.read()
    req = urllib.request.Request(
        STT_URL, data=audio,
        headers={"Content-Type": "application/octet-stream"})
    with urllib.request.urlopen(req, timeout=180) as r:
        d = json.load(r)
    return d.get("text") if d.get("ok") else None
