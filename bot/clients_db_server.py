#!/usr/bin/env python3
"""clients-db — локальный MCP-сервер доступа к базе клиентов «Порции».

Единственный путь агента к данным клиентов (shell закрыт).
Только стандартная библиотека. Порт по умолчанию 18770 (env PORTION_DB_PORT).
"""
import json
import os
import sqlite3
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

LISTEN_PORT = int(os.environ.get("PORTION_DB_PORT", "18770"))
BASE = Path("/home/vsevolod/portion/bot")
DB = BASE / "clients.db"
LOG_FILE = BASE / "clients_db.log"
KNOWN_PROTOCOLS = {"2024-11-05", "2025-03-26", "2025-06-18"}

_lock = threading.Lock()
_sessions = {}


def log(msg):
    try:
        with _lock, open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + str(msg) + "\n")
    except OSError:
        pass


def con():
    c = sqlite3.connect(DB, timeout=10)
    c.row_factory = sqlite3.Row
    return c


def _profile(uid):
    with con() as c:
        row = c.execute(
            "SELECT user_id, name, age, height_cm, weight_kg, goal, goal_kcal, gender, "
            "restrictions, preferences, style, updated_at FROM clients WHERE user_id = ?",
            (uid,)).fetchone()
    return dict(row) if row else {"user_id": uid, "exists": False}


def _facts(uid, limit):
    with con() as c:
        rows = c.execute(
            "SELECT fact, created_at FROM facts WHERE user_id = ? ORDER BY id DESC LIMIT ?",
            (uid, min(int(limit or 20), 100))).fetchall()
    return [dict(r) for r in rows]


def _diary(uid, date, limit):
    q = "SELECT date, meal, food, grams, kcal, protein, fat, carbs FROM diary WHERE user_id = ?"
    args = [uid]
    if date:
        q += " AND date = ?"
        args.append(date)
    q += " ORDER BY id DESC LIMIT ?"
    args.append(min(int(limit or 50), 200))
    with con() as c:
        rows = c.execute(q, args).fetchall()
    return [dict(r) for r in rows]


def _weights(uid, limit):
    with con() as c:
        rows = c.execute(
            "SELECT date, kg FROM weights WHERE user_id = ? ORDER BY id DESC LIMIT ?",
            (uid, min(int(limit or 30), 100))).fetchall()
    return [dict(r) for r in rows]


def _update(uid, fields):
    allowed = ["name", "age", "height_cm", "weight_kg", "goal", "goal_kcal", "gender",
               "restrictions", "preferences", "style"]
    updates, args = [], []
    for k in allowed:
        if k in fields and fields[k] is not None:
            updates.append(f"{k} = ?")
            args.append(fields[k])
    if not updates:
        return {"ok": False, "error": "нет полей для обновления"}
    now = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    updates.append("updated_at = ?")
    args.append(now)
    args.append(uid)
    with con() as c:
        cur = c.execute(f"UPDATE clients SET {', '.join(updates)} WHERE user_id = ?", args)
        if cur.rowcount == 0:
            c.execute("INSERT INTO clients (user_id, created_at, updated_at) VALUES (?,?,?)", (uid, now, now))
            c.execute(f"UPDATE clients SET {', '.join(updates)} WHERE user_id = ?", args)
    return {"ok": True, "fields": {k: fields[k] for k in allowed if k in fields and fields[k] is not None}}


def _add_fact(uid, fact):
    fact = str(fact or "").strip()
    if not fact or len(fact) > 500:
        return {"ok": False, "error": "факт пустой или длиннее 500 символов"}
    with con() as c:
        c.execute("INSERT INTO facts (user_id, fact, created_at) VALUES (?,?,?)",
                  (uid, fact, time.strftime("%Y-%m-%dT%H:%M:%S%z")))
    return {"ok": True}


def _add_diary(uid, d):
    food = str(d.get("food") or "").strip()
    if not food:
        return {"ok": False, "error": "нет поля food"}
    with con() as c:
        c.execute(
            "INSERT INTO diary (user_id, date, meal, food, grams, kcal, protein, fat, carbs, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (uid, d.get("date") or time.strftime("%Y-%m-%d"), d.get("meal"), food,
             d.get("grams"), d.get("kcal"), d.get("protein"), d.get("fat"), d.get("carbs"),
             time.strftime("%Y-%m-%dT%H:%M:%S%z")))
    return {"ok": True}


def _add_weight(uid, d):
    try:
        kg = float(d.get("kg"))
    except (TypeError, ValueError):
        return {"ok": False, "error": "kg — не число"}
    with con() as c:
        c.execute("INSERT INTO weights (user_id, date, kg) VALUES (?,?,?)",
                  (uid, d.get("date") or time.strftime("%Y-%m-%d"), kg))
    return {"ok": True}


TOOL_FUNCS = {
    "clients_db_get_profile": lambda a: _profile(a.get("user_id")),
    "clients_db_get_facts": lambda a: {"facts": _facts(a.get("user_id"), a.get("limit", 20))},
    "clients_db_add_fact": lambda a: _add_fact(a.get("user_id"), a.get("fact")),
    "clients_db_update_profile": lambda a: _update(a.get("user_id"), a),
    "clients_db_add_diary": lambda a: _add_diary(a.get("user_id"), a),
    "clients_db_get_diary": lambda a: {"entries": _diary(a.get("user_id"), a.get("date"), a.get("limit", 50))},
    "clients_db_add_weight": lambda a: _add_weight(a.get("user_id"), a),
    "clients_db_get_weights": lambda a: {"weights": _weights(a.get("user_id"), a.get("limit", 30))},
}

CUSTOM_TOOLS = [
    {"name": "clients_db_get_profile", "description": "Ключевой профиль клиента (имя, возраст, рост, вес, цель, норма калорий, стиль общения).",
     "inputSchema": {"type": "object", "properties": {"user_id": {"type": "integer"}}, "required": ["user_id"]}},
    {"name": "clients_db_get_facts", "description": "Факты и события о клиенте (последние записи).",
     "inputSchema": {"type": "object", "properties": {"user_id": {"type": "integer"}, "limit": {"type": "integer"}}, "required": ["user_id"]}},
    {"name": "clients_db_add_fact", "description": "Записать новый факт о клиенте (событие, предпочтение).",
     "inputSchema": {"type": "object", "properties": {"user_id": {"type": "integer"}, "fact": {"type": "string"}}, "required": ["user_id", "fact"]}},
    {"name": "clients_db_update_profile", "description": "Точечно обновить профиль клиента (передавай только изменённые поля).",
     "inputSchema": {"type": "object", "properties": {
         "user_id": {"type": "integer"}, "name": {"type": "string"}, "age": {"type": "integer"},
         "height_cm": {"type": "number"}, "weight_kg": {"type": "number"}, "goal": {"type": "string"},
         "goal_kcal": {"type": "number"}, "gender": {"type": "string"},
         "restrictions": {"type": "string"}, "preferences": {"type": "string"}, "style": {"type": "string"}},
         "required": ["user_id"]}},
    {"name": "clients_db_add_diary", "description": "Записать приём пищи в дневник клиента.",
     "inputSchema": {"type": "object", "properties": {
         "user_id": {"type": "integer"}, "date": {"type": "string"}, "meal": {"type": "string"},
         "food": {"type": "string"}, "grams": {"type": "number"}, "kcal": {"type": "number"},
         "protein": {"type": "number"}, "fat": {"type": "number"}, "carbs": {"type": "number"}},
         "required": ["user_id", "food"]}},
    {"name": "clients_db_get_diary", "description": "Записи дневника клиента (за дату или последние).",
     "inputSchema": {"type": "object", "properties": {
         "user_id": {"type": "integer"}, "date": {"type": "string"}, "limit": {"type": "integer"}},
         "required": ["user_id"]}},
    {"name": "clients_db_add_weight", "description": "Записать вес клиента за дату.",
     "inputSchema": {"type": "object", "properties": {
         "user_id": {"type": "integer"}, "date": {"type": "string"}, "kg": {"type": "number"}},
         "required": ["user_id", "kg"]}},
    {"name": "clients_db_get_weights", "description": "История веса клиента.",
     "inputSchema": {"type": "object", "properties": {
         "user_id": {"type": "integer"}, "limit": {"type": "integer"}}, "required": ["user_id"]}},
]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_GET(self):
        self._json({"jsonrpc": "2.0", "error": {"code": -32000,
                    "message": "GET stream not supported"}}, status=405)

    def _json(self, obj, status=200, extra=None, body=None):
        data = body if body is not None else json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        for k, v in extra or []:
            self.send_header(k, v)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        try:
            msg = json.loads(body)
        except Exception:  # noqa: BLE001
            return self._json({"jsonrpc": "2.0", "id": None,
                               "error": {"code": -32700, "message": "parse error"}}, status=400)
        if not isinstance(msg, dict):
            return self._json({"jsonrpc": "2.0", "id": None,
                               "error": {"code": -32600, "message": "invalid request"}}, status=400)
        rid, method = msg.get("id"), msg.get("method")

        if str(method).startswith("notifications/"):
            return self._json(None, status=202, body=b"")

        if method == "initialize":
            sid = str(uuid.uuid4())
            _sessions[sid] = time.time()
            client_proto = (msg.get("params") or {}).get("protocolVersion")
            proto = client_proto if client_proto in KNOWN_PROTOCOLS else "2024-11-05"
            return self._json({
                "jsonrpc": "2.0", "id": rid,
                "result": {
                    "protocolVersion": proto,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "clients-db", "version": "1.0.0"},
                },
            }, extra=[("mcp-session-id", sid)])

        if method == "tools/list":
            return self._json({"jsonrpc": "2.0", "id": rid, "result": {"tools": CUSTOM_TOOLS}})

        if method == "tools/call":
            params = msg.get("params") or {}
            name, args = params.get("name"), params.get("arguments") or {}
            fn = TOOL_FUNCS.get(name)
            if not fn:
                return self._json({"jsonrpc": "2.0", "id": rid,
                                   "error": {"code": -32601, "message": f"unknown tool {name}"}})
            try:
                result = fn(args if isinstance(args, dict) else {})
                log(f"{name} {args if isinstance(args, dict) else {}}")
                return self._json({"jsonrpc": "2.0", "id": rid, "result": {
                    "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]}})
            except Exception as e:  # noqa: BLE001
                log(f"ERR {name}: {e}")
                return self._json({"jsonrpc": "2.0", "id": rid,
                                   "error": {"code": -32603, "message": str(e)}})

        return self._json({"jsonrpc": "2.0", "id": rid,
                           "error": {"code": -32601, "message": f"method {method} not found"}})


def main():
    srv = ThreadingHTTPServer(("127.0.0.1", LISTEN_PORT), Handler)
    log(f"clients-db listening on {LISTEN_PORT}")
    srv.serve_forever()


if __name__ == "__main__":
    main()
