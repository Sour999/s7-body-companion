# -*- coding: utf-8 -*-
"""s7-body-companion：体成分分析面板（多用户自动识别版）"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from datetime import date, datetime
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import bodycalc
import mqtt_push
from mqtt_push import mqtt_probe

BASE = Path(__file__).resolve().parent
DATA_DIR = BASE / "data"
STATIC_DIR = BASE / "static"

MEASURE_FILE_CANDIDATES = [
    Path(os.environ["S7_MEASURE_FILE"]) if os.environ.get("S7_MEASURE_FILE") else None,
    Path("/srv/s7-proxy/measurements.jsonl"),
    Path.home() / "s7-proxy" / "measurements.jsonl",
    BASE / "data" / "measurements.jsonl",
]
MEASURE_FILE_CANDIDATES = [p for p in MEASURE_FILE_CANDIDATES if p]

USERS_FILE = DATA_DIR / "users.json"
PROFILE_OLD_FILE = DATA_DIR / "profile.json"
BINDINGS_FILE = DATA_DIR / "manual_bindings.json"
CACHE_FILE = DATA_DIR / "latest.json"

_lock = threading.Lock()


# ---------------- 日期与年龄工具 ----------------
def _parse_birth(raw) -> date | None:
    if not raw:
        return None
    s = str(raw).strip()[:10]
    try:
        if len(s) == 7:  # YYYY-MM
            return date(int(s[:4]), int(s[5:7]), 1)
        return date.fromisoformat(s)
    except Exception:
        return None


def age_from_birth(birth: date, today: date | None = None) -> int:
    today = today or date.today()
    return today.year - birth.year - ((today.month, today.day) < (birth.month, birth.day))


def next_birthday(birth: date, today: date | None = None) -> date:
    today = today or date.today()
    try:
        nb = birth.replace(year=today.year)
    except ValueError:
        nb = date(today.year, 3, 1)
    if nb < today:
        try:
            nb = birth.replace(year=today.year + 1)
        except ValueError:
            nb = date(today.year + 1, 3, 1)
    return nb


def age_detail(birth: date, today: date | None = None) -> dict:
    today = today or date.today()
    years = age_from_birth(birth, today)
    total_months = (today.year - birth.year) * 12 + (today.month - birth.month)
    if today.day < birth.day:
        total_months -= 1
    months = max(total_months - years * 12, 0)
    label = f"{years} 岁 {months} 个月" if months else f"{years} 岁"
    return {"age": years, "months_after": months, "label": label}


def age_at(birth: date | None, when: date, fallback_age: int) -> int:
    if birth:
        return age_from_birth(birth, when)
    return fallback_age


# ---------------- 多用户配置管理 ----------------
def slugify(text: str) -> str:
    s = re.sub(r"[^\w\s-]", "", text.lower()).strip()
    return re.sub(r"[-\s]+", "_", s) or "user"


def load_users() -> list[dict]:
    """读取用户配置。若不存在 users.json 但有旧 profile.json 则自动升级迁移。"""
    if USERS_FILE.exists():
        try:
            users = json.loads(USERS_FILE.read_text())
            if isinstance(users, list) and len(users) > 0:
                return [clean_user_data(u) for u in users]
        except Exception:
            pass

    # 迁移旧单用户配置
    old_p = {}
    if PROFILE_OLD_FILE.exists():
        try:
            old_p = json.loads(PROFILE_OLD_FILE.read_text())
        except Exception:
            pass

    default_u = {
        "id": "u_default",
        "name": old_p.get("name", "成员A"),
        "height_cm": float(old_p.get("height_cm", 175)),
        "sex": "male" if old_p.get("sex", "male") == "male" else "female",
        "birth_date": old_p.get("birth_date", "1990-01"),
        "age": int(old_p.get("age", 36)),
        "weight_min": 70.0,
        "weight_max": 95.0,
        "is_default": True,
    }

    users = [clean_user_data(default_u)]
    save_users(users)
    return users


def clean_user_data(u: dict) -> dict:
    birth = _parse_birth(u.get("birth_date"))
    today = date.today()
    if birth:
        detail = age_detail(birth, today)
        age = detail["age"]
        age_label = detail["label"]
        age_source = "birth_date"
        days_to_bd = (next_birthday(birth, today) - today).days
        birth_out = f"{birth.year:04d}-{birth.month:02d}"
    else:
        age = int(u.get("age", 30))
        age_label = f"{age} 岁（估算）"
        age_source = "estimate"
        days_to_bd = None
        birth_out = None

    uid = str(u.get("id") or "").strip()
    if not uid:
        uid = f"u_{slugify(u.get('name', 'user'))}"

    w_min = float(u.get("weight_min") or 40.0)
    w_max = float(u.get("weight_max") or 120.0)
    if w_min > w_max:
        w_min, w_max = w_max, w_min

    return {
        "id": uid,
        "name": str(u.get("name", "用户"))[:20],
        "height_cm": float(u.get("height_cm", 175)),
        "sex": "male" if u.get("sex", "male") == "male" else "female",
        "birth_date": birth_out,
        "age": age,
        "age_label": age_label,
        "age_source": age_source,
        "days_to_birthday": days_to_bd,
        "weight_min": round(w_min, 1),
        "weight_max": round(w_max, 1),
        "is_default": bool(u.get("is_default", False)),
    }


def save_users(users: list[dict]) -> list[dict]:
    cleaned = [clean_user_data(u) for u in users]
    if not any(u["is_default"] for u in cleaned) and cleaned:
        cleaned[0]["is_default"] = True
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    USERS_FILE.write_text(json.dumps(cleaned, ensure_ascii=False, indent=2))
    return cleaned


# ---------------- 手动绑定/认领记录 ----------------
def load_bindings() -> dict[str, str]:
    if BINDINGS_FILE.exists():
        try:
            return json.loads(BINDINGS_FILE.read_text())
        except Exception:
            pass
    return {}


def save_binding(rec_id: str, user_id: str):
    bindings = load_bindings()
    if user_id:
        bindings[rec_id] = user_id
    else:
        bindings.pop(rec_id, None)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    BINDINGS_FILE.write_text(json.dumps(bindings, ensure_ascii=False, indent=2))


# ---------------- 数据读取与自动识别 ----------------
def measure_file() -> Path:
    for c in MEASURE_FILE_CANDIDATES:
        if c.exists():
            return c
    return MEASURE_FILE_CANDIDATES[0]


def read_measurements(limit: int | None = None) -> list[dict]:
    f = measure_file()
    rows = []
    try:
        with f.open() as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except Exception:
                    pass
    except FileNotFoundError:
        pass
    rows.sort(key=lambda r: r.get("received_at", ""))
    return rows[-limit:] if limit else rows


def match_user_for_record(weight_kg: float, rec_id: str, users: list[dict], bindings: dict[str, str]) -> dict | None:
    """根据手动绑定 or 体重区间自动识别所属用户。"""
    # 1. 优先使用人工手动绑定/认领
    if rec_id in bindings:
        target_uid = bindings[rec_id]
        for u in users:
            if u["id"] == target_uid:
                return u

    # 2. 自动区间识别
    matched = []
    for u in users:
        if u["weight_min"] <= weight_kg <= u["weight_max"]:
            center = (u["weight_min"] + u["weight_max"]) / 2.0
            dist = abs(weight_kg - center)
            matched.append((dist, u))

    if matched:
        matched.sort(key=lambda x: x[0])
        return matched[0][1]

    return None


def analyze_row(row: dict, user: dict) -> dict:
    z6 = None
    imp = row.get("impedance_ohm") or []
    if len(imp) >= 6:
        z6 = float(imp[5])

    birth = _parse_birth(user.get("birth_date"))
    when = date.today()
    ts = row.get("received_at")
    if ts:
        try:
            when = datetime.fromisoformat(str(ts).replace("Z", "+00:00")).date()
        except Exception:
            pass
    age = age_at(birth, when, user.get("age", 30))

    r = bodycalc.compute_all(
        row.get("weight_kg", 0.0),
        user["height_cm"],
        age,
        user["sex"],
        z6,
    )
    proxy_fat = row.get("fat_percent")
    rec_id = f"{ts}_{row.get('weight_kg')}"

    return {
        "rec_id": rec_id,
        "time": ts,
        "mac": row.get("device_mac"),
        "weight_kg": row.get("weight_kg"),
        "impedance": imp,
        "z6_ohm": z6,
        "proxy_fat_percent": proxy_fat,
        "user_id": user["id"],
        "user_name": user["name"],
        "age_used": age,
        "analysis": r,
        "fat_status": bodycalc.fat_status(r["fat_percent"], user["sex"]),
    }


def build_all_data() -> dict:
    users = load_users()
    bindings = load_bindings()
    rows = read_measurements()

    # 对所有称重记录进行匹配与解析
    processed_rows = []
    user_rows_map: dict[str, list[dict]] = {u["id"]: [] for u in users}
    unmatched_rows = []

    for r in rows:
        w = float(r.get("weight_kg", 0.0))
        ts = r.get("received_at", "")
        rec_id = f"{ts}_{w}"
        u = match_user_for_record(w, rec_id, users, bindings)
        if u:
            item = analyze_row(r, u)
            user_rows_map[u["id"]].append(item)
            processed_rows.append(item)
        else:
            # 标记为未匹配的访客/待认领数据
            item = {
                "rec_id": rec_id,
                "time": ts,
                "mac": r.get("device_mac"),
                "weight_kg": w,
                "impedance": r.get("impedance_ohm") or [],
                "z6_ohm": float(r["impedance_ohm"][5]) if (r.get("impedance_ohm") and len(r["impedance_ohm"]) >= 6) else None,
                "proxy_fat_percent": r.get("fat_percent"),
                "user_id": "unmatched",
                "user_name": "未认领记录/访客",
                "analysis": None,
                "fat_status": "未知",
            }
            unmatched_rows.append(item)
            processed_rows.append(item)

    # 主默认用户
    default_u = next((u for u in users if u["is_default"]), users[0])

    payload = {
        "users": users,
        "default_user_id": default_u["id"],
        "user_data": {
            u["id"]: {
                "user": u,
                "measurements": user_rows_map[u["id"]],
                "latest": user_rows_map[u["id"]][-1] if user_rows_map[u["id"]] else None,
            }
            for u in users
        },
        "unmatched_measurements": unmatched_rows,
        "all_records_count": len(rows),
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "source_file": str(measure_file()),
    }

    try:
        CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        CACHE_FILE.write_text(json.dumps(payload, ensure_ascii=False))
    except Exception:
        pass

    return payload


def rebuild_and_push():
    payload = build_all_data()
    marker = DATA_DIR / "ha.update"
    try:
        marker.write_text(json.dumps(payload, ensure_ascii=False))
    except Exception:
        pass
    try:
        mqtt_push.push(payload)
    except Exception as e:
        print(f"[mqtt] push skipped: {e}", flush=True)
    return payload


# ---------------- HTTP Handler ----------------
class Handler(SimpleHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/api/data":
            with _lock:
                payload = build_all_data()
            return self._send(200, json.dumps(payload, ensure_ascii=False).encode(), "application/json; charset=utf-8")
        if path == "/api/ha_status":
            mqtt_ok = mqtt_probe()
            ha_ok = False
            try:
                urllib.request.urlopen("http://127.0.0.1:8123/api/", timeout=3)
                ha_ok = True
            except urllib.error.HTTPError:
                ha_ok = True
            except Exception:
                ha_ok = False
            return self._send(200, json.dumps({"mqtt": mqtt_ok, "ha_api": ha_ok, "channel": "command_line"}).encode(), "application/json")
        if path == "/api/recompute":
            with _lock:
                payload = rebuild_and_push()
            return self._send(200, json.dumps({"ok": True}, ensure_ascii=False).encode(), "application/json; charset=utf-8")
        if path.startswith("/static/"):
            f = (STATIC_DIR / path[len("/static/"):]).resolve()
            if not str(f).startswith(str(STATIC_DIR)) or not f.is_file():
                return self._send(404, b"not found", "text/plain")
            mime = "application/javascript" if f.suffix == ".js" else "text/plain"
            return self._send(200, f.read_bytes(), mime)
        if path == "/" or path == "/index.html":
            f = BASE / "templates" / "index.html"
            return self._send(200, f.read_bytes(), "text/html; charset=utf-8")
        return self._send(404, b"not found", "text/plain")

    def do_POST(self):
        path = urlparse(self.path).path
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n)

        if path == "/api/users/save":
            try:
                body = json.loads(raw)
                users_list = body.get("users", [])
                if not isinstance(users_list, list) or not users_list:
                    raise ValueError("至少需要保留一个用户成员")
                saved = save_users(users_list)
                with _lock:
                    payload = rebuild_and_push()
                return self._send(200, json.dumps({"ok": True, "users": saved}, ensure_ascii=False).encode(), "application/json")
            except Exception as e:
                return self._send(400, json.dumps({"ok": False, "error": str(e)}).encode(), "application/json")

        if path == "/api/claim":
            try:
                body = json.loads(raw)
                rec_id = str(body.get("rec_id") or "")
                user_id = str(body.get("user_id") or "")
                if not rec_id:
                    raise ValueError("缺失 rec_id")
                save_binding(rec_id, user_id)
                with _lock:
                    payload = rebuild_and_push()
                return self._send(200, json.dumps({"ok": True}, ensure_ascii=False).encode(), "application/json")
            except Exception as e:
                return self._send(400, json.dumps({"ok": False, "error": str(e)}).encode(), "application/json")

        return self._send(404, b"not found", "text/plain")


def main():
    port = int(os.environ.get("PORT", "8765"))
    srv = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(f"s7-body-companion listening on :{port}", flush=True)

    def watcher():
        last_size = -1
        last_mtime = -1
        while True:
            try:
                f = measure_file()
                st = f.stat()
                sig = (st.st_size, st.st_mtime)
                if sig != (last_size, last_mtime):
                    if last_size >= 0:
                        with _lock:
                            rebuild_and_push()
                        print("[watcher] new measurement processed and updated", flush=True)
                    last_size, last_mtime = sig
            except Exception:
                pass
            time.sleep(15)

    threading.Thread(target=watcher, daemon=True).start()
    srv.serve_forever()


if __name__ == "__main__":
    main()
