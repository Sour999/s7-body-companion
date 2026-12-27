# -*- coding: utf-8 -*-
"""推送最新体成分到 Home Assistant。

两条通道：
1. MQTT Discovery（如果 broker 可用，自动发现实体）
2. HA 标记文件 + custom component 轮询（无 MQTT 时兜底，写 data/ha.update）
"""
from __future__ import annotations

import json
import socket
import time
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent / "data"

# MQTT 配置：默认尝试本机 broker；连不上就静默跳过
MQTT_HOST = "127.0.0.1"
MQTT_PORT = 1883


def _mqtt_publish(topic: str, payload: str, retain=True) -> bool:
    """极简 MQTT v3.1.1 QoS0 发布（无 paho 依赖）。失败返回 False。"""
    try:
        sock = socket.create_connection((MQTT_HOST, MQTT_PORT), timeout=2)
    except Exception:
        return False
    try:
        # CONNECT
        client_id = b"s7-body"
        flags = 0x02  # clean session
        vh = b"\x00\x04MQTT\x04" + bytes([flags]) + (60).to_bytes(2, "big")
        payload_conn = bytes([len(client_id) >> 8, len(client_id) & 0xFF]) + client_id
        pkt = b"\x10" + _varint(len(vh) + len(payload_conn)) + vh + payload_conn
        sock.sendall(pkt)
        resp = sock.recv(4)
        if len(resp) < 4 or resp[0] != 0x20:
            return False
        # PUBLISH (QoS0, retain)
        tb = topic.encode()
        body = (len(tb) >> 8).to_bytes(1, "big") + (len(tb) & 0xFF).to_bytes(1, "big") + tb + payload.encode()
        head = 0x30 | (0x01 if retain else 0x00)
        sock.sendall(bytes([head]) + _varint(len(body)) + body)
        time.sleep(0.05)
        return True
    except Exception:
        return False
    finally:
        try:
            sock.close()
        except Exception:
            pass


def _varint(n: int) -> bytes:
    out = b""
    while True:
        b = n % 128
        n //= 128
        if n > 0:
            b |= 0x80
        out += bytes([b])
        if n == 0:
            return out


def mqtt_probe() -> bool:
    """只测 broker 可达性（CONNECT + CONNACK），不发布。"""
    try:
        sock = socket.create_connection((MQTT_HOST, MQTT_PORT), timeout=2)
    except Exception:
        return False
    try:
        client_id = b"s7body-probe"
        vh = b"\x00\x04MQTT\x04" + bytes([0x02]) + (60).to_bytes(2, "big")
        payload_conn = bytes([len(client_id) >> 8, len(client_id) & 0xFF]) + client_id
        pkt = b"\x10" + _varint(len(vh) + len(payload_conn)) + vh + payload_conn
        sock.sendall(pkt)
        resp = sock.recv(4)
        return len(resp) >= 4 and resp[0] == 0x20
    except Exception:
        return False
    finally:
        try:
            sock.close()
        except Exception:
            pass


SENSORS = [
    ("weight_kg", "体重", "kg", "measurement", "mdi:scale-bathroom"),
    ("bmi", "BMI", "", "measurement", "mdi:human"),
    ("fat_percent", "体脂率", "%", "measurement", "mdi:percent"),
    ("lbm_kg", "去脂体重", "kg", "measurement", "mdi:dumbbell"),
    ("muscle_kg", "肌肉量", "kg", "measurement", "mdi:arm-flex"),
    ("bone_kg", "骨量", "kg", "measurement", "mdi:bone"),
    ("water_percent", "水分率", "%", "measurement", "mdi:water"),
    ("protein_percent", "蛋白质率", "%", "measurement", "mdi:food-steak"),
    ("visceral_fat", "内脏脂肪等级", "", "measurement", "mdi:hexagon-multiple"),
    ("bmr_kcal", "基础代谢", "kcal", "", "mdi:fire"),
    ("metabolic_age", "代谢年龄", "岁", "", "mdi:calendar-heart"),
    ("z6_ohm", "双脚阻抗", "Ω", "", "mdi:omega"),
]


def push(payload: dict):
    latest = payload.get("latest") or {}
    if not latest:
        return
    profile = payload.get("profile", {})
    analysis = latest.get("analysis", {})
    values = {
        "weight_kg": latest.get("weight_kg"),
        "bmi": analysis.get("bmi"),
        "fat_percent": analysis.get("fat_percent"),
        "lbm_kg": analysis.get("lbm_kg"),
        "muscle_kg": analysis.get("muscle_kg"),
        "bone_kg": analysis.get("bone_kg"),
        "water_percent": analysis.get("water_percent"),
        "protein_percent": analysis.get("protein_percent"),
        "visceral_fat": analysis.get("visceral_fat"),
        "bmr_kcal": analysis.get("bmr_kcal"),
        "metabolic_age": analysis.get("metabolic_age"),
        "z6_ohm": latest.get("z6_ohm"),
    }
    ts = latest.get("time") or time.strftime("%Y-%m-%dT%H:%M:%S%z")

    base = "home/s7body"
    ok_any = False
    for key, name, unit, state_class, icon in SENSORS:
        v = values.get(key)
        if v is None:
            continue
        cfg_topic = f"{base}/{key}/config"
        cfg = {
            "name": f"S7 {name}",
            "unique_id": f"s7body_{key}",
            "state_topic": f"{base}/{key}/state",
            "icon": icon,
        }
        if unit:
            cfg["unit_of_measurement"] = unit
        if state_class:
            cfg["state_class"] = state_class
        cfg["json_attributes_topic"] = f"{base}/{key}/attr"
        cfg["device"] = {
            "identifiers": ["s7_body_companion"],
            "name": "S7 体成分分析",
            "manufacturer": "s7-proxy",
            "model": "Phicomm S7 via proxy",
        }
        if _mqtt_publish(cfg_topic, json.dumps(cfg)):
            _mqtt_publish(f"{base}/{key}/state", json.dumps(v))
            _mqtt_publish(
                f"{base}/{key}/attr",
                json.dumps({"measured_at": ts, "height_cm": profile.get("height_cm"), "age": profile.get("age"), "sex": profile.get("sex")}, ensure_ascii=False),
            )
            ok_any = True

    # 无论 MQTT 成败，都写 HA 标记文件（custom component 兜底通道）
    try:
        (DATA_DIR / "ha.update").write_text(
            json.dumps({"values": values, "measured_at": ts}, ensure_ascii=False)
        )
    except Exception:
        pass
    print(f"[mqtt] push {'ok' if ok_any else 'unavailable (fallback file written)'}", flush=True)
