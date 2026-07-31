#!/usr/bin/env python3
"""
Smart Ranch Sensor Gateway (gateway.py)
========================================
아두이노/ESP32 시리얼 센서 데이터를 브라우저 앱(index.html)로 중계하고,
웹 제어 명령을 시리얼로 되돌려 보내는 표준 라이브러리 전용 게이트웨이.

동작
----
1. 시리얼 포트에서 센서 라인을 읽습니다 (아두이노가 JSON 한 줄씩 출력):
     {"sensor":"ELEC_M","value":0.045,"ts":1700000000}
   미지정 센서 값도 전달되며, 앱이 정의된 SENSOR_DEFS에 매칭합니다.
2. 읽은 값을 /events (SSE) 로 브라우저에 스트리밍합니다.
3. /control (POST) 로 들어온 웹 제어 명령을 시리얼로 전송합니다:
     {"device":"F1:fan","state":"on"}  ->  TX  "SET:F1:fan:on"
4. 시리얼 포트가 없거나 -p 미지정이면 데모 모드로 자동 센서 데이터를 생성합니다.

실행
----
  python3 gateway.py --port /dev/ttyUSB0 --baud 9600
  python3 gateway.py -p /dev/cu.usbmodem101
  python3 gateway.py              # 데모 모드 (시뮬레이션 센서)

브라우저 앱은 설정 → 센서·하드웨어 연동에서 호스트/포트를 맞추고 "설정 저장"하면
EventSource로 연결됩니다. 기본 포트는 8765입니다.
"""
import argparse
import json
import queue
import random
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

# ── 센서 시뮬레이션 정의 (데모 모드) ─────────────────────────────────────────
# 앱 index.html 의 SENSOR_DEFS 와 동일한 ID 를 사용합니다.
# cumulative 센서는 짧은 간격으로 작은 펄스(증분)를, 순시 센서는 값을 갱신합니다.
SIM_SENSORS = {
    "ELEC_M":      {"unit": "kWh",   "interval": 30, "pulse": 0.00892 * 30},
    "FUEL_M":      {"unit": "L",     "interval": 40, "pulse": 0.00070 * 40},
    "FEED_M":      {"unit": "kg",    "interval": 25, "pulse": 0.00571 * 25},
    "TRUCK_G":     {"unit": "km",    "interval": 60, "pulse": 0.00305 * 60},
    "CH4_A":       {"unit": "kg/일", "interval": 50, "base": 102.0, "spread": 6},
    "MANURE_A":    {"unit": "kg/일", "interval": 50, "base": 27.5, "spread": 2},
    "TEMP_S":      {"unit": "°C",    "interval": 20, "base": 24.0, "spread": 1.5},
    "AMBIENT_CO2": {"unit": "ppm",   "interval": 30, "base": 421.0, "spread": 10},
}

# 브라우저 SSE 클라이언트 대기열 (스레드 안전)
clients: "queue.Queue[str]" = queue.Queue()
serial_tx = None  # 열린 시리얼 객체 (선택적 pyserial)
stop_event = threading.Event()


def broadcast(payload: dict) -> None:
    """모든 대기 클라이언트에 JSON 이벤트 전송."""
    clients.put(json.dumps(payload, ensure_ascii=False))


def read_serial(port: str, baud: int) -> None:
    """아두이노 시리얼을 읽어 센서 라인을 브로드캐스트. (선택적 pyserial)"""
    global serial_tx
    try:
        import serial  # pyserial (선택)
    except ImportError:
        print("[gateway] pyserial 없음 — 데모 모드로 실행합니다.", file=sys.stderr)
        return
    try:
        ser = serial.Serial(port, baud, timeout=1)
        serial_tx = ser
        print(f"[gateway] 시리얼 연결: {port} @ {baud}", file=sys.stderr)
        while not stop_event.is_set():
            line = ser.readline().decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                m = json.loads(line)
                if "sensor" in m:
                    m["type"] = "reading"
                    broadcast(m)
            except json.JSONDecodeError:
                # 아두이노에서 JSON 외 디버그 출력이 섞여도 무시하지 않고 그대로 전달
                broadcast({"type": "raw", "line": line})
    except Exception as exc:
        print(f"[gateway] 시리얼 오류: {exc}", file=sys.stderr)
        serial_tx = None


def demo_loop() -> None:
    """데모 모드: 정의된 센서가 시뮬레이션 읽기값을 주기적으로 생성."""
    last = {k: 0 for k in SIM_SENSORS}
    while not stop_event.is_set():
        now = time.time()
        for sid, cfg in SIM_SENSORS.items():
            if now - last[sid] >= cfg["interval"]:
                last[sid] = now
                if "pulse" in cfg:
                    value = round(cfg["pulse"] * (0.7 + random.random() * 0.6), 4)
                else:
                    value = round(
                        cfg["base"] * (0.95 + random.random() * 0.1)
                        + (random.random() - 0.5) * cfg["spread"],
                        2,
                    )
                broadcast({"type": "reading", "sensor": sid, "value": value, "ts": int(now)})
        time.sleep(0.2)


def handle_control(body: dict) -> None:
    """웹 제어 명령을 시리얼(또는 데모 로그)로 전달."""
    device = body.get("device", "")
    state = body.get("state", "on")
    cmd = f"SET:{device}:{state}"
    if serial_tx is not None:
        try:
            serial_tx.write((cmd + "\n").encode())
        except Exception as exc:
            print(f"[gateway] 제어 전송 실패: {exc}", file=sys.stderr)
            return
    print(f"[gateway] 제어 → {cmd}", file=sys.stderr)
    broadcast({"type": "control", "device": device, "state": state, "echo": True})


class Handler(BaseHTTPRequestHandler):
    server_version = "SmartRanchGateway/1.0"

    def log_message(self, fmt, *args):  # 요청 로그 축소
        print("[gateway] " + fmt % args, file=sys.stderr)

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/events":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self._cors()
            self.end_headers()
            try:
                while not stop_event.is_set():
                    try:
                        data = clients.get(timeout=15)
                    except queue.Empty:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                        continue
                    self.wfile.write(("data: " + data + "\n\n").encode("utf-8"))
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        # 헬스체크
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self._cors()
        self.end_headers()
        self.wfile.write(json.dumps({"ok": True, "demo": serial_tx is None}).encode())
        return

    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/control":
            try:
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                handle_control(body)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self._cors()
                self.end_headers()
                self.wfile.write(b'{"ok": true}')
            except Exception as exc:
                self.send_response(400)
                self._cors()
                self.end_headers()
                self.wfile.write(json.dumps({"ok": False, "error": str(exc)}).encode())
            return
        self.send_response(404)
        self.end_headers()


def main() -> None:
    ap = argparse.ArgumentParser(description="Smart Ranch Sensor Gateway")
    ap.add_argument("-p", "--port", default="", help="시리얼 포트 (예: /dev/ttyUSB0). 미지정 시 데모 모드")
    ap.add_argument("-b", "--baud", type=int, default=9600, help="시리얼 속도 (기본 9600)")
    ap.add_argument("-H", "--host", default="0.0.0.0", help="HTTP 바인드 주소 (기본 0.0.0.0)")
    ap.add_argument("-P", "--http-port", type=int, default=8765, help="HTTP 포트 (기본 8765)")
    args = ap.parse_args()

    threads = []
    if args.port:
        threads.append(threading.Thread(target=read_serial, args=(args.port, args.baud), daemon=True))
    else:
        threads.append(threading.Thread(target=demo_loop, daemon=True))
    for t in threads:
        t.start()

    httpd = ThreadingHTTPServer((args.host, args.http_port), Handler)
    print(f"[gateway] 수신 대기: http://{args.host}:{args.http_port}  (SSE /events, POST /control)", file=sys.stderr)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        stop_event.set()
        httpd.shutdown()


if __name__ == "__main__":
    main()
