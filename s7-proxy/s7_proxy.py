#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
s7_proxy.py —— 斐讯 S7 / S7PE 体脂秤「云端透传 + 本地留档」代理

用途
    秤的原厂固件会主动 TCP 连云端上传测量数据（写死 IPv4，无 TLS、无设备认证）。
    本程序在中间做一次透明转发：收到秤的连接后原样转发给真实云端，云端回包也
    原样转回，字节级不做任何修改 —— 所以派健康 App 照常能同步；
    同时旁路解析 0x8062 测量帧，把体重 / 六路阻抗落到本地 JSONL，并可选发 MQTT
    给 Home Assistant，从而「云与本地兼得」。

安全
    - 只读旁路：解析失败不影响转发，永不改写任何字节。
    - 无第三方依赖，纯标准库；MQTT 为可选（缺 paho-mqtt 时自动降级为纯留档）。

用法
    python3 s7_proxy.py --config config.json      # 正式运行
    python3 s7_proxy.py --self-test               # 离线自检（不需要秤）
    python3 s7_proxy.py --print-frame <hex>       # 解析一段抓包
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import socket
import struct
import sys
import threading
import time
from datetime import datetime

# ── 协议常量（与 phicomm-s7d 抓包结论一致）────────────────────────────────
XOR_KEY = 0x55
WIRE_HEADER = b"\x00\xff"          # 线上头（解码后为 55 aa）
DECODED_HEADER = b"\x55\xaa"
CMD_MEASUREMENT = b"\x80\x62"      # 0x8062 测量数据帧
MEASUREMENT_LEN = 64
DEFAULT_PORT = 30101

log = logging.getLogger("s7proxy")


# ══════════════════════════════════════════════════════════════════════
# 协议解析
# ══════════════════════════════════════════════════════════════════════

def xor55(data: bytes) -> bytes:
    return bytes(b ^ XOR_KEY for b in data)


def crc16_modbus(data: bytes) -> int:
    crc = 0xFFFF
    for value in data:
        crc ^= value
        for _ in range(8):
            if crc & 1:
                crc = (crc >> 1) ^ 0xA001
            else:
                crc >>= 1
    return crc


def crc_valid(frame: bytes) -> bool:
    """解码后的帧：[2:len-4) 参与 CRC，CRC 存于最后 2 字节（大端）。"""
    if len(frame) < 8 or frame[:2] != DECODED_HEADER:
        return False
    if struct.unpack(">H", frame[2:4])[0] != len(frame):
        return False
    want = struct.unpack(">H", frame[-2:])[0]
    return crc16_modbus(frame[2:-4]) == want


def body_fat(weight_kg: float, height_cm: float, impedance: float, sex: str) -> float:
    """Sun et al. 2003 BIA 去脂体重回归（与 phicomm-s7d 一致）。"""
    h2r = height_cm * height_cm / impedance
    if sex == "female":
        ffm = -9.53 + 0.69 * h2r + 0.17 * weight_kg + 0.02 * impedance
    else:
        ffm = -10.68 + 0.65 * h2r + 0.26 * weight_kg + 0.02 * impedance
    return (1 - ffm / weight_kg) * 100.0


def parse_measurement(frame: bytes, height_cm: float, sex: str) -> dict | None:
    """解析解码后的 0x8062 帧。非测量帧返回 None。"""
    if len(frame) != MEASUREMENT_LEN or frame[26:28] != CMD_MEASUREMENT:
        return None

    weight = struct.unpack(">H", frame[43:45])[0] / 100.0
    impedance = [struct.unpack("<H", frame[45 + i * 2:47 + i * 2])[0] / 10.0
                 for i in range(6)]
    plausible = [i + 1 for i, z in enumerate(impedance) if 250 <= z <= 800]

    fat = None
    if weight > 0 and 250 <= impedance[5] <= 800:
        fat = round(body_fat(weight, height_cm, impedance[5], sex), 2)

    return {
        "received_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "device_mac": ":".join(f"{b:02x}" for b in frame[12:18]),
        "weight_kg": weight,
        "impedance_ohm": impedance,
        "status": frame[57],
        "fat_percent": fat,
        "fat_channel": 6,
        "plausible_channels": plausible,
        "crc_valid": crc_valid(frame),
    }


class FrameScanner:
    """
    只读的流式分帧器。喂进原始字节，吐出解码后的完整帧。
    分帧失败（假头、长度异常）时只丢 1 字节重新同步，绝不影响转发。
    """

    def __init__(self) -> None:
        self._buf = bytearray()

    def feed(self, chunk: bytes) -> list[bytes]:
        self._buf.extend(chunk)
        frames: list[bytes] = []
        while True:
            start = self._buf.find(WIRE_HEADER)
            if start < 0:
                # 保留最后 1 字节，防止头被切在两个 chunk 之间
                del self._buf[:max(0, len(self._buf) - 1)]
                break
            if start:
                del self._buf[:start]
            if len(self._buf) < 4:
                break
            length = struct.unpack(">H", xor55(bytes(self._buf[2:4])))[0]
            if length < 32 or length > 4096:
                del self._buf[:1]          # 假头，跳过
                continue
            if len(self._buf) < length:
                break
            frames.append(xor55(bytes(self._buf[:length])))
            del self._buf[:length]
        return frames


# ══════════════════════════════════════════════════════════════════════
# 本地留档
# ══════════════════════════════════════════════════════════════════════

class Store:
    def __init__(self, path: str) -> None:
        self.path = path
        self._lock = threading.Lock()
        directory = os.path.dirname(os.path.abspath(path))
        os.makedirs(directory, exist_ok=True)

    def append(self, item: dict) -> None:
        line = json.dumps(item, ensure_ascii=False) + "\n"
        with self._lock:
            with open(self.path, "a", encoding="utf-8") as fp:
                fp.write(line)
                fp.flush()
                os.fsync(fp.fileno())

    def count(self) -> int:
        if not os.path.exists(self.path):
            return 0
        with open(self.path, "rb") as fp:
            return sum(1 for _ in fp)


# ══════════════════════════════════════════════════════════════════════
# MQTT（可选，用于 HA）
# ══════════════════════════════════════════════════════════════════════

class MqttPublisher:
    """
    发布到 HA（MQTT Discovery 自动发现）。缺 paho-mqtt 时整体降级为空操作。
    去重：与上一条体重差 < 0.05kg 且 z6 未变、且间隔 < dedupe_sec 时不再发布，
    避免同一次称重被 HA 记成多条。
    """

    def __init__(self, cfg: dict) -> None:
        self.cfg = cfg
        self.prefix = cfg.get("topic_prefix", "s7/proxy")
        self.dedupe_sec = float(cfg.get("dedupe_sec", 120))
        self._last: dict[str, tuple[dict, float]] = {}   # MAC -> (记录, 时间戳)
        self._client = None

        try:
            import paho.mqtt.client as mqtt  # type: ignore
        except ImportError:
            log.warning("未安装 paho-mqtt，MQTT 发布已禁用（仅写 JSONL）")
            return

        client = mqtt.Client(client_id=cfg.get("client_id", "s7-proxy"))
        if cfg.get("username"):
            client.username_pw_set(cfg["username"], cfg.get("password") or "")
        client.will_set(f"{self.prefix}/availability", "offline", retain=True)
        client.reconnect_delay_set(min_delay=2, max_delay=60)
        try:
            client.connect(cfg["host"], int(cfg.get("port", 1883)), keepalive=30)
        except OSError as exc:
            log.warning("MQTT 连接失败（%s），先继续纯留档", exc)
            return
        client.loop_start()
        self._client = client
        client.publish(f"{self.prefix}/availability", "online", retain=True)
        self._publish_discovery()

    def _discovery(self, component: str, object_id: str, payload: dict) -> None:
        assert self._client is not None
        topic = f"homeassistant/{component}/{self.prefix.replace('/', '_')}_{object_id}/config"
        self._client.publish(topic, json.dumps(payload, ensure_ascii=False), retain=True)

    def _publish_discovery(self) -> None:
        device = {
            "identifiers": ["phicomm_s7_proxy"],
            "name": self.cfg.get("device_name", "Phicomm S7"),
            "manufacturer": "Phicomm",
            "model": "S7 / S7PE (云端透传代理)",
        }
        base = {
            "availability_topic": f"{self.prefix}/availability",
            "device": device,
        }
        state = f"{self.prefix}/state"
        for component, oid, name, tpl, unit, dclass in [
            ("sensor", "weight", "体重", "{{ value_json.weight_kg }}", "kg", "weight"),
            ("sensor", "fat", "体脂率", "{{ value_json.fat_percent }}", "%", None),
            ("sensor", "z6", "第六路阻抗", "{{ value_json.impedance_6 }}", "Ω", None),
            ("sensor", "bmi", "BMI", "{{ value_json.bmi }}", None, None),
        ]:
            payload = dict(base, name=name, unique_id=f"s7proxy_{oid}",
                           state_topic=state, value_template=tpl,
                           state_class="measurement")
            if unit:
                payload["unit_of_measurement"] = unit
            if dclass:
                payload["device_class"] = dclass
            self._discovery(component, oid, payload)

    def publish(self, item: dict) -> None:
        if self._client is None:
            return
        now = time.time()
        # 去重按 MAC 分别记录，多台秤互不干扰
        mac = item["device_mac"]
        last, last_ts = self._last.get(mac, (None, 0.0))
        if last and now - last_ts < self.dedupe_sec:
            same_w = abs(item["weight_kg"] - last["weight_kg"]) < 0.05
            same_z = abs(item["impedance_ohm"][5] - last["impedance_ohm"][5]) < 1.0
            if same_w and same_z:
                log.debug("%s 同一次称重，跳过 MQTT 发布", mac)
                return
        self._last[mac] = (item, now)

        height = float((item.get("profile") or {}).get("height_cm") or 0)
        bmi = None
        if height and item["weight_kg"] > 0:
            h = height / 100.0
            bmi = round(item["weight_kg"] / (h * h), 2)

        state = {
            "weight_kg": item["weight_kg"],
            "fat_percent": item["fat_percent"],
            "impedance_6": item["impedance_ohm"][5],
            "bmi": bmi,
            "mac": mac,
            "device_name": item.get("device_name"),
            "measured_at": item["received_at"],
        }
        payload = json.dumps(state, ensure_ascii=False)
        # 统一状态主题（HA 实体读这里）+ 按 MAC 分开的主题（多秤时各看各的）
        self._client.publish(f"{self.prefix}/state", payload, retain=True)
        slug = mac.replace(":", "")
        self._client.publish(f"{self.prefix}/{slug}/state", payload, retain=True)


    def close(self) -> None:
        if self._client is None:
            return
        self._client.publish(f"{self.prefix}/availability", "offline", retain=True)
        time.sleep(0.2)
        self._client.loop_stop()
        self._client.disconnect()


# ══════════════════════════════════════════════════════════════════════
# 转发
# ══════════════════════════════════════════════════════════════════════

def original_dst(sock: socket.socket) -> tuple[str, int] | None:
    """
    经 iptables/nftables DNAT 过来的连接，可用 SO_ORIGINAL_DST 读出秤原本要连的
    地址。这正好用来「发现」秤现在到底连哪个云端 IP（派健康可能换了地址）。
    """
    if not sys.platform.startswith("linux"):
        return None
    try:
        raw = sock.getsockopt(socket.SOL_IP, 80, 16)  # SO_ORIGINAL_DST
        _family, port, ip = struct.unpack("!HH4s", raw[:8])
        return socket.inet_ntoa(ip), port
    except OSError:
        return None


class Proxy:
    def __init__(self, cfg: dict, store: Store, mqtt: MqttPublisher | None) -> None:
        self.cfg = cfg
        self.store = store
        self.mqtt = mqtt
        self.upstream = (cfg["upstream_host"], int(cfg.get("upstream_port", DEFAULT_PORT)))
        self.timeout = float(cfg.get("upstream_timeout_sec", 10))
        # MAC -> {"name": 显示名, "sex": male/female, "height_cm": 身高}
        # 多人/多秤场景下用来把测量归到具体人和各自的体脂参数上
        self.devices = {k.lower().replace("-", ":"): v
                        for k, v in (cfg.get("devices") or {}).items()}

    def _profile_for(self, mac: str) -> tuple[str, float, str]:
        """返回 (显示名, 身高cm, 性别)；未登记的 MAC 回落到全局默认。"""
        dev = self.devices.get(mac.lower())
        name = (dev or {}).get("name") or self.cfg.get("device_name", "Phicomm S7")
        height = float((dev or {}).get("height_cm") or self.cfg.get("height_cm", 175))
        sex = (dev or {}).get("sex") or self.cfg.get("sex", "male")
        return name, height, sex

    def _parse_into(self, chunk: bytes, scanner: FrameScanner, peer: str) -> None:
        for frame in scanner.feed(chunk):
            cmd = frame[26:28].hex() if len(frame) >= 28 else "?"
            if not crc_valid(frame):
                log.warning("[%s] CRC 校验失败 cmd=0x%s len=%d（仍已原样转发）",
                            peer, cmd, len(frame))
            # 先用占位参数探一次，拿到 MAC 后再用该设备自己的身高/性别重算体脂
            item = parse_measurement(frame, 175.0, "male")
            if item is None:
                log.info("[%s] 帧 cmd=0x%s len=%d", peer, cmd, len(frame))
                continue
            name, height, sex = self._profile_for(item["device_mac"])
            item = parse_measurement(frame, height, sex) or item
            item["device_name"] = name
            item["profile"] = {"height_cm": height, "sex": sex}
            self.store.append(item)
            log.info("[%s] 测量 %s(%s) %.2fkg z6=%.1fΩ 体脂=%s",
                     peer, name, item["device_mac"], item["weight_kg"],
                     item["impedance_ohm"][5],
                     "-" if item["fat_percent"] is None else f"{item['fat_percent']}%")

            if self.mqtt:
                self.mqtt.publish(item)

    def handle(self, client: socket.socket, peer: str) -> None:
        want = original_dst(client)
        target = self.upstream
        if want and want[1] != int(self.cfg.get("listen_port", DEFAULT_PORT)):
            log.info("[%s] 秤原本想连 %s:%d —— 若与此处 upstream 不一致，"
                     "请把 config.json 的 upstream_host/upstream_port 改成它",
                     peer, want[0], want[1])

        try:
            server = socket.create_connection(target, timeout=self.timeout)
        except OSError as exc:
            log.error("[%s] 连不上云端 %s:%d (%s)，本次转发放弃",
                      peer, target[0], target[1], exc)
            client.close()
            return

        log.info("[%s] 转发 → %s:%d", peer, target[0], target[1])
        server.settimeout(None)

        def pump(src: socket.socket, dst: socket.socket, parse: bool) -> None:
            scanner = FrameScanner()
            try:
                while True:
                    chunk = src.recv(4096)
                    if not chunk:
                        break
                    dst.sendall(chunk)          # 先转发，保证实时性
                    if parse:
                        try:
                            self._parse_into(chunk, scanner, peer)
                        except Exception as exc:   # 解析永不影响转发
                            log.warning("[%s] 解析异常（已忽略）: %s", peer, exc)
            except OSError as exc:
                log.debug("[%s] 连接结束: %s", peer, exc)
            finally:
                try:
                    dst.shutdown(socket.SHUT_WR)
                except OSError:
                    pass

        up = threading.Thread(target=pump, args=(client, server, True), daemon=True)
        down = threading.Thread(target=pump, args=(server, client, False), daemon=True)
        up.start()
        down.start()
        up.join()
        down.join()
        for sock in (client, server):
            try:
                sock.close()
            except OSError:
                pass
        log.info("[%s] 连接关闭", peer)

    def serve_forever(self) -> None:
        bind = self.cfg.get("listen_host", "0.0.0.0")
        port = int(self.cfg.get("listen_port", DEFAULT_PORT))
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind((bind, port))
            listener.listen(16)
            log.info("监听 %s:%d → 云端 %s:%d | 记录 %s | 已有 %d 条",
                     bind, port, self.upstream[0], self.upstream[1],
                     self.store.path, self.store.count())
            while True:
                client, addr = listener.accept()
                peer = f"{addr[0]}:{addr[1]}"
                threading.Thread(target=self.handle, args=(client, peer),
                                 daemon=True).start()


# ══════════════════════════════════════════════════════════════════════
# 自检 / CLI
# ══════════════════════════════════════════════════════════════════════

SAMPLE_FRAME = ("55aa00400000000100000001b4e62d0f4439ffffffffffff00008062017c"
                "000000000400330005000301001b2b0604fe04fe04fe04fe04fe125500"
                "000000e748")


def self_test() -> int:
    frame = bytes.fromhex(SAMPLE_FRAME)
    assert crc_valid(frame), "CRC 校验失败"
    item = parse_measurement(frame, 175.0, "male")
    assert item is not None
    assert item["weight_kg"] == 69.55, item["weight_kg"]
    assert item["fat_percent"] is not None and abs(item["fat_percent"] - 16.51) < 0.01, item["fat_percent"]

    wire = xor55(frame)                                   # 线上形态（00 ff 开头）
    assert wire[:2] == WIRE_HEADER
    scanner = FrameScanner()
    frames = scanner.feed(b"\x00\x01\x02" + wire[:20])     # 分片喂入 + 前置噪声
    assert frames == [], "不应在帧未完整时吐出"
    frames = scanner.feed(wire[20:])
    assert len(frames) == 1 and frames[0] == frame, "分片重组失败"
    print("self-test OK  体重=%.2fkg 体脂=%.2f%% 阻抗=%s"
          % (item["weight_kg"], item["fat_percent"],
             "/".join(f"{z:.1f}" for z in item["impedance_ohm"])))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="斐讯 S7/S7PE 云端透传 + 本地留档代理")
    parser.add_argument("--config", default="config.json")
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--print-frame", metavar="HEX", help="解析一段十六进制帧")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )

    if args.self_test:
        return self_test()

    if args.print_frame:
        frame = bytes.fromhex(args.print_frame)
        print("CRC 有效:", crc_valid(frame))
        print(json.dumps(parse_measurement(frame, 175.0, "male"),
                         ensure_ascii=False, indent=2))
        return 0

    with open(args.config, encoding="utf-8") as fp:
        cfg = json.load(fp)
    cfg.setdefault("listen_port", DEFAULT_PORT)

    store = Store(cfg.get("data_file", "measurements.jsonl"))
    mqtt = None
    if cfg.get("mqtt", {}).get("enabled"):
        mqtt_cfg = dict(cfg["mqtt"])
        mqtt_cfg.setdefault("height_cm", cfg.get("height_cm"))
        mqtt = MqttPublisher(mqtt_cfg)
    try:
        Proxy(cfg, store, mqtt).serve_forever()
    except KeyboardInterrupt:
        log.info("收到中断，退出")
    finally:
        if mqtt:
            mqtt.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
