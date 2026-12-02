#!/usr/bin/env python3
"""Модуль работы с SQLite-базой продукта «Порция»."""
import sqlite3
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

MSK = ZoneInfo("Europe/Moscow")
BASE = Path("/home/vsevolod/portion/bot")
DB = BASE / "clients.db"

EMPTY_PROFILE = {
    "name": None, "age": None, "height_cm": None, "weight_kg": None,
    "goal": None, "restrictions": "", "preferences": "", "style": "",
}

SCHEMA = """
    CREATE TABLE IF NOT EXISTS clients (
        user_id INTEGER PRIMARY KEY,
        name TEXT, age INTEGER, height_cm REAL, weight_kg REAL,
        goal TEXT, goal_kcal REAL, gender TEXT,
        restrictions TEXT, preferences TEXT,
        style TEXT, created_at TEXT, updated_at TEXT
    );
    CREATE TABLE IF NOT EXISTS facts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER, fact TEXT, created_at TEXT
    );
    CREATE TABLE IF NOT EXISTS diary (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER, date TEXT, meal TEXT, food TEXT,
        grams REAL, kcal REAL, protein REAL, fat REAL, carbs REAL,
        created_at TEXT
    );
    CREATE TABLE IF NOT EXISTS weights (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER, date TEXT, kg REAL
    );
    CREATE TABLE IF NOT EXISTS onboarding (
        user_id INTEGER PRIMARY KEY,
        step TEXT,
        updated_at TEXT
    );
    CREATE TABLE IF NOT EXISTS msg_limits (
        user_id INTEGER,
        day TEXT,
        count INTEGER,
        PRIMARY KEY (user_id, day)
    );
"""


def db_init():
    con = sqlite3.connect(DB, timeout=10)
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(SCHEMA)
    con.commit()
    return con


def get_step(uid):
    con = db_init()
    row = con.execute("SELECT step FROM onboarding WHERE user_id = ?", (uid,)).fetchone()
    con.close()
    return row[0] if row else None


def set_step(uid, step):
    con = db_init()
    con.execute(
        "INSERT INTO onboarding (user_id, step, updated_at) VALUES (?,?,?) "
        "ON CONFLICT(user_id) DO UPDATE SET step = excluded.step, updated_at = excluded.updated_at",
        (uid, step, datetime.now(MSK).isoformat(timespec="seconds")))
    con.commit()
    con.close()


def load_profile(uid):
    """Только ключевое для промпта."""
    con = db_init()
    row = con.execute(
        "SELECT name, age, height_cm, weight_kg, goal, restrictions, preferences, style "
        "FROM clients WHERE user_id = ?", (uid,)).fetchone()
    con.close()
    if row:
        return {
            "name": row[0], "age": row[1], "height_cm": row[2], "weight_kg": row[3],
            "goal": row[4], "restrictions": row[5] or "", "preferences": row[6] or "",
            "style": row[7] or "",
        }
    return dict(EMPTY_PROFILE)


def profile_block(uid):
    p = load_profile(uid)
    lines = [f"[Память о клиенте — только ключевое из профиля: "
             f"имя: {p['name'] or '—'}, возраст: {p['age'] or '—'}, рост: {p['height_cm'] or '—'} см, "
             f"вес: {p['weight_kg'] or '—'} кг, цель: {p['goal'] or '—'}, "
             f"ограничения: {p['restrictions'] or '—'}, предпочтения: {p['preferences'] or '—'}, "
             f"стиль общения: {p['style'] or '—'}]",
             "Полная память клиента — во внешней базе SQLite: /home/vsevolod/portion/bot/clients.db",
             "Таблицы: clients (ключевой профиль), facts (все факты и события), diary (дневник питания), weights (вес по датам).",
             "Работай с базой через shell: sqlite3 /home/vsevolod/portion/bot/clients.db \"SQL-запрос\".",
             "Новые факты и записи дневника пиши в БАЗУ, а не в промпт. В промпт-блоке (clients) держи только ключевое, "
             "обновляй его точечно и коротко, без каши."]
    return "\n".join(lines)


def save_goal(uid, goal):
    con = db_init()
    now = datetime.now(MSK).isoformat(timespec="seconds")
    if goal:
        con.execute("UPDATE clients SET goal = ?, updated_at = ? WHERE user_id = ?", (goal, now, uid))
        if con.total_changes == 0:
            con.execute("INSERT INTO clients (user_id, goal, created_at, updated_at) VALUES (?,?,?,?)",
                        (uid, goal, now, now))
    con.commit()
    con.close()


def set_goal_kcal(uid, n):
    con = db_init()
    con.execute("UPDATE clients SET goal_kcal = ?, updated_at = ? WHERE user_id = ?",
                (n, datetime.now(MSK).isoformat(timespec="seconds"), uid))
    con.commit()
    con.close()


def bump_msg_count(uid):
    """Регистрирует сообщение за сегодня. Возвращает (count, ok): count — сколько уже, ok — не превышен лимит."""
    con = db_init()
    day = datetime.now(MSK).strftime("%Y-%m-%d")
    con.execute(
        "INSERT INTO msg_limits (user_id, day, count) VALUES (?,?,1) "
        "ON CONFLICT(user_id, day) DO UPDATE SET count = count + 1",
        (uid, day))
    con.commit()
    count = con.execute("SELECT count FROM msg_limits WHERE user_id = ? AND day = ?", (uid, day)).fetchone()[0]
    con.close()
    return count, count <= 50
