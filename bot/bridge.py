#!/usr/bin/env python3
"""Мост продукта «Порция»: приём сообщений, лимиты, сценарий, параллельная обработка."""
import fcntl
import json
import re
import signal
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import agent as ag
import db
import scenario as sc

MSK = ZoneInfo("Europe/Moscow")
BASE = Path("/home/vsevolod/portion/bot")
CONFIG = BASE / "config.json"
OFFSET = BASE / "telegram_offset.json"
SESSIONS = BASE / "telegram_sessions.json"
LOCK = BASE / "telegram_agent.lock"
POLL_TIMEOUT = 50
MAX_MSG_LEN = 3000
MAX_MSG_DAY = 50
WORKERS = 4

_user_locks = {}
_locks_guard = threading.Lock()


def user_lock(uid):
    with _locks_guard:
        if uid not in _user_locks:
            _user_locks[uid] = threading.Lock()
        return _user_locks[uid]


def load_offset():
    if OFFSET.exists():
        try:
            return int(OFFSET.read_text().strip())
        except Exception:  # noqa: BLE001
            pass
    return 0


def save_offset(off):
    OFFSET.write_text(str(off))


def load_sessions():
    if SESSIONS.exists():
        try:
            return json.loads(SESSIONS.read_text())
        except Exception:  # noqa: BLE001
            return {}
    return {}


def save_sessions(data):
    lf = (SESSIONS.with_suffix(".lock")).open("w")
    fcntl.flock(lf, fcntl.LOCK_EX)
    try:
        current = load_sessions()
        current.update(data)
        tmp = SESSIONS.with_suffix(".tmp")
        tmp.write_text(json.dumps(current, ensure_ascii=False, indent=0))
        tmp.replace(SESSIONS)
    finally:
        fcntl.flock(lf, fcntl.LOCK_UN)
        lf.close()


def poll(offset, timeout):
    return ag.api(
        "getUpdates",
        {"offset": offset, "timeout": timeout, "allowed_updates": ["message", "callback_query"]},
        timeout=timeout + 25,
    ).get("result", [])


# ---------------------------------------------------------------- сценарий

def handle_start(chat_id, uid):
    db.set_step(uid, "goal")
    ag.send(chat_id, sc.START_TEXT, sc.START_KB)
    ag.log(f"start [{uid}]")


def handle_callback(cb):
    data = cb.get("data") or ""
    uid = cb["from"]["id"]
    chat_id = cb["message"]["chat"]["id"]
    try:
        ag.api("answerCallbackQuery", {"callback_query_id": cb["id"]})
    except Exception:  # noqa: BLE001
        pass
    ag.log(f"cb [{uid}]: {data}")

    if data in sc.GOALS:
        db.save_goal(uid, sc.GOALS[data])
        db.set_step(uid, "kcal")
        ag.send(chat_id, sc.GOAL_BRANCH[sc.GOALS[data]], sc.KCAL_KB)
    elif data == "kcal:manual":
        db.set_step(uid, "kcal_manual")
        ag.send(chat_id, "Напиши свою норму в калориях — например, 1800.")
    elif data == "kcal:calc":
        db.set_step(uid, "kcal_params")
        ag.send(chat_id, sc.CALC_TEXT)
    elif data == "kcal:skip":
        db.set_step(uid, "active")
        ag.send(chat_id, sc.SKIP_TEXT + "\n\n" + sc.LEVEL3)


def handle(upd, cfg):
    msg = upd.get("message")
    if not msg or not msg.get("text") and not msg.get("voice"):
        return
    chat_id = msg["chat"]["id"]
    user = msg.get("from") or {}
    name = user.get("first_name") or "пользователь"
    uid = user.get("id")
    session_key = f"user:{uid}"

    text = (msg.get("text") or "").strip()
    if msg.get("voice"):
        try:
            transcript = ag.transcribe_voice(msg["voice"]["file_id"])
        except Exception as e:  # noqa: BLE001
            ag.log(f"stt fail: {str(e)[:150]}")
            transcript = None
        if not transcript:
            ag.send(chat_id, "🎤 Не разобрала голосовое — попробуй ещё раз 🙏")
            return
        ag.log(f"stt [{name} {uid}]: {transcript[:200]}")
        text = "[голосовое] " + transcript
    if not text:
        return

    # лимит длины
    if len(text) > MAX_MSG_LEN:
        ag.send(chat_id, f"Ой, слишком длинное сообщение — максимум {MAX_MSG_LEN} символов. "
                         f"Сократи, пожалуйста, и пришли ещё раз.")
        return
    # лимит сообщений в день
    count, ok = db.bump_msg_count(uid)
    if not ok:
        ag.send(chat_id, f"На сегодня лимит сообщений исчерпан ({MAX_MSG_DAY} шт.). "
                         f"Вернёмся к разговору завтра! 👋")
        ag.log(f"limit [{uid}]: {count}")
        return

    ag.log(f"in [{name} {uid}]: {text[:200]}")

    text = re.sub(rf"@\w+bot\b", "", text).strip() or "привет"

    if text in ("/start", "старт"):
        handle_start(chat_id, uid)
        return
    low = text.lower()
    if any(k in low for k in ("посчитай норму", "посчитать норму", "рассчитай норму")):
        db.set_step(uid, "kcal_params")
        ag.send(chat_id, sc.CALC_TEXT)
        return
    if text in ("/help", "помощь"):
        ag.send(chat_id, "Я веду твой дневник питания, считаю калории и БЖУ и подсказываю по еде.\n\n"
                         "Просто напиши, что ты съел — например, «омлет из 2 яиц и кофе».\n"
                         "Команды: /start — начать заново, /reset — очистить диалог.")
        return
    if text.lower() in ("/reset", "/new", "новый чат"):
        save_sessions({session_key: None})
        ag.send(chat_id, "🧹 Начал новый диалог.")
        ag.log(f"reset {session_key}")
        return

    step = db.get_step(uid)
    # «Да, введу сам» → число обрабатываем сами, без агента
    if step == "kcal_manual":
        num = re.sub(r"\s", "", text).rstrip(".")
        if num.isdigit():
            n = int(num)
            db.set_goal_kcal(uid, n)
            db.set_step(uid, "active")
            ag.send(chat_id, f"Записал: {n} ккал. Если позже захочешь пересчитать — просто скажи.\n\n{sc.LEVEL3}")
            ag.log(f"kcal_manual [{uid}]: {n}")
            return

    try:
        ag.api("sendChatAction", {"chat_id": chat_id, "action": "typing"}, timeout=20)
    except Exception:  # noqa: BLE001
        pass
    ts = datetime.now(MSK).strftime("%d.%m.%Y %H:%M MSK")
    step_note = ""
    if step == "kcal_manual":
        step_note = (
            "[Сценарий] Клиент должен ввести норму калорий числом, но прислал: «{t}». Если это всё же число "
            "(можно с точкой/пробелами) — сохрани через MCP clients_db_update_profile {{user_id: {u}, goal_kcal: <n>}} "
            "и clients_db_update_profile {{user_id: {u}, ...}}; шаг onboarding переведёт мост. Ответь: «Записал: <n> ккал. "
            "Если позже захочешь пересчитать — просто скажи.» + [ТЕКСТ УРОВНЯ 3] ниже. Если не число — вежливо переспроси одним вопросом.\n"
            "[ТЕКСТ УРОВНЯ 3]:\n{lvl}"
        ).format(t=text, u=uid, lvl=sc.LEVEL3)
    elif step == "kcal_params":
        step_note = (
            "[Сценарий] Клиент считает норму калорий или пропускает. Сообщение: «{t}».\n"
            "- Если это «пропусти/позже/не сейчас/давай потом» — НЕ считай: просто ответь [ТЕКСТОМ УРОВНЯ 3] ниже "
            "(шаг onboarding переведёт мост).\n"
            "- Если в сообщении есть параметры (пол, возраст, рост, вес, активность) — разбери их и посчитай базовый обмен "
            "(Миффлин-Сан Жеор: мужчины 10·кг + 6,25·см − 5·лет + 5; женщины − 161), умножь на активность "
            "(сидячая ×1,2; лёгкая ×1,375; средняя ×1,55; высокая ×1,725). Сохрани через MCP clients_db_update_profile "
            "{{user_id: {u}, gender: ..., age: ..., height_cm: ..., weight_kg: ..., goal_kcal: ...}}. "
            "Ответь: «Твоя норма примерно N ккал.» + [ТЕКСТ УРОВНЯ 3] ниже.\n"
            "- Если параметров не хватает — задай один короткий уточняющий вопрос.\n"
            "[ТЕКСТ УРОВНЯ 3]:\n{lvl}"
        ).format(t=text, u=uid, lvl=sc.LEVEL3)
    prompt = (
        f"[личный чат; {ts}; автор: {name} (telegram id {uid})]\n\n"
        f"{ag.CORE_PROTOCOL}\n\n"
        f"{db.profile_block(uid)}\n\n"
        f"{step_note}\n\n"
        f"[Сообщение пользователя]\n{text}"
    )
    sessions = load_sessions()
    reply = ag.ask_agent(prompt, session_key, sessions) or "⚠️ Не смог обработать сообщение. Попробуй ещё раз."
    if session_key in sessions:
        save_sessions({session_key: sessions[session_key]})
    try:
        ag.send(chat_id, reply)
        ag.log(f"out [{name} {uid}]: {reply[:200]}")
    except Exception as e:  # noqa: BLE001
        ag.log(f"send fail: {e}")


# ---------------------------------------------------------------- цикл

def process_update(upd, cfg):
    """Один апдейт: callback — сразу; сообщение — под блокировкой пользователя (параллельно между пользователями)."""
    if "callback_query" in upd:
        handle_callback(upd["callback_query"])
        return
    msg = upd.get("message") or {}
    uid = (msg.get("from") or {}).get("id")
    if uid is None:
        return
    with user_lock(uid):
        handle(upd, cfg)


def run_loop():
    def stop(_sig, _frm):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    ag.log("loop started")
    cfg = json.loads(CONFIG.read_text())
    poll_fails = 0
    offset = load_offset()
    executor = ThreadPoolExecutor(max_workers=WORKERS)
    try:
        while True:
            try:
                updates = poll(offset, POLL_TIMEOUT)
                for upd in updates:
                    offset = upd["update_id"] + 1
                    executor.submit(process_update, upd, cfg)
                if updates:
                    save_offset(offset)  # после постановки в работу — апдейт не потеряется
                poll_fails = 0
            except KeyboardInterrupt:
                break
            except Exception as e:  # noqa: BLE001
                poll_fails += 1
                if poll_fails == 1 or poll_fails % 30 == 0:
                    ag.log(f"poll fail x{poll_fails}: {str(e)[:120]}")
                time.sleep(5)
    finally:
        executor.shutdown(wait=True)
    ag.log("loop stopped")


def main():
    lock = LOCK.open("w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return
    if "--loop" in sys.argv:
        run_loop()
    else:
        cfg = json.loads(CONFIG.read_text())
        for upd in poll(load_offset(), 0):
            process_update(upd, cfg)


if __name__ == "__main__":
    main()
