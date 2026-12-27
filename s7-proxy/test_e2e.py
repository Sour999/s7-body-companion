#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
test_e2e.py —— 离线端到端验证（不需要真的秤）

拓扑：假秤 ──> s7_proxy ──> 假云端
断言：① 秤收到的回包与假云端发出的字节完全一致（透传无损）
      ② JSONL 里落下了这条测量记录
      ③ 连续两次相同称重只留档一次发布（去重逻辑在 MQTT 层，此处只验证落盘）
"""

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from s7_proxy import xor55, FrameScanner, crc_valid  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))

REQUEST = bytes.fromhex(
    "55aa00400000000100000001b4e62d0f4439ffffffffffff00008062017c"
    "000000000400330005000301001b2b0604fe04fe04fe04fe04fe125500"
    "000000e748")
# 假云端回包：借协议形状造一个 0xc062 确认帧（长度 64，命令 0xc062）
REPLY_DECODED = bytearray(64)
REPLY_DECODED[:2] = b"\x55\xaa"
REPLY_DECODED[2:4] = (64).to_bytes(2, "big")
REPLY_DECODED[26:28] = b"\xc0\x62"
from s7_proxy import crc16_modbus  # noqa: E402

REPLY_DECODED[-2:] = crc16_modbus(bytes(REPLY_DECODED[2:-4])).to_bytes(2, "big")
REPLY = bytes(REPLY_DECODED)
REPLY_WIRE = xor55(REPLY)

results = {}


def fake_cloud(port: int) -> None:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", port))
    srv.listen(4)
    results["cloud_ready"] = True
    conn, _ = srv.accept()
    scanner = FrameScanner()
    got = b""
    conn.settimeout(5)
    try:
        while True:
            chunk = conn.recv(4096)
            if not chunk:
                break
            got += chunk
            scanner.feed(chunk)
            if len(got) >= len(xor55(REQUEST)):
                break
        results["cloud_rx"] = got
        conn.sendall(REPLY_WIRE)
        time.sleep(0.6)
    finally:
        conn.close()
        srv.close()


def main() -> int:
    cloud_port, proxy_port = 38101, 38102
    data_file = os.path.join(tempfile.mkdtemp(prefix="s7proxy-"), "m.jsonl")
    cfg = {
        "listen_host": "127.0.0.1",
        "listen_port": proxy_port,
        "upstream_host": "127.0.0.1",
        "upstream_port": cloud_port,
        "data_file": data_file,
        "height_cm": 175,
        "sex": "male",
        "mqtt": {"enabled": False},
    }
    cfg_path = os.path.join(os.path.dirname(data_file), "config.json")
    with open(cfg_path, "w", encoding="utf-8") as fp:
        json.dump(cfg, fp)

    threading.Thread(target=fake_cloud, args=(cloud_port,), daemon=True).start()
    while not results.get("cloud_ready"):
        time.sleep(0.02)

    proc = subprocess.Popen([sys.executable, os.path.join(HERE, "s7_proxy.py"),
                             "--config", cfg_path],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    time.sleep(1.2)

    scale = socket.create_connection(("127.0.0.1", proxy_port), timeout=5)
    scale.sendall(xor55(REQUEST))
    rx = b""
    scale.settimeout(5)
    try:
        while len(rx) < len(REPLY_WIRE):
            chunk = scale.recv(4096)
            if not chunk:
                break
            rx += chunk
    finally:
        scale.close()
    time.sleep(0.8)
    proc.terminate()
    out = proc.communicate(timeout=10)[0]

    ok = True

    # ① 字节级透传：秤收到的线上字节 == 云端发出的线上字节
    if rx == REPLY_WIRE:
        print("[PASS] 透传无损：秤收到 %d 字节，与云端回包完全一致" % len(rx))
    else:
        ok = False
        print("[FAIL] 回包不一致\n  收到 %s\n  期望 %s" % (rx.hex(), REPLY_WIRE.hex()))

    # ② 云端确实收到了秤的原始帧
    if results.get("cloud_rx") == xor55(REQUEST):
        print("[PASS] 云端收到原始测量帧（%d 字节）" % len(results["cloud_rx"]))
    else:
        ok = False
        print("[FAIL] 云端未收到预期帧")

    # ③ 本地留档
    rows = []
    if os.path.exists(data_file):
        with open(data_file, encoding="utf-8") as fp:
            rows = [json.loads(line) for line in fp if line.strip()]
    if len(rows) == 1 and rows[0]["weight_kg"] == 69.55:
        print("[PASS] 本地留档 1 条：%.2fkg 体脂 %s%% z6=%.1fΩ"
              % (rows[0]["weight_kg"], rows[0]["fat_percent"],
                 rows[0]["impedance_ohm"][5]))
    else:
        ok = False
        print("[FAIL] 留档异常：%s" % rows)

    if not ok:
        print("\n--- 代理日志 ---\n" + out)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
