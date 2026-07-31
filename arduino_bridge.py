#!/usr/bin/env python3
"""
스마트 목장 게이트웨이 브릿지 (표준 라이브러리 전용, 의존성 0)

역할
- 정적 파일 서빙: index.html 등 앱 폴더를 그대로 웹으로 제공
- POST /api/measure : 아두이노/ESP32 센서 노드가 측정값을 전송 (누적/순시)
- GET  /api/latest  : 최신 측정값 조회 (웹앱 폴링용)
- GET  /events      : SSE 스트림 (웹앱 EventSource 자동 갱신용)
- GET  /api/health  : 연결 상태 확인

센서 ID는 index.html 의 SENSOR_DEFS 와 동일해야 합니다.
  ELEC_M(전력 kWh) FUEL_M(경유 L) FEED_M(사료 kg) TRUCK_G(수송 km)
  CH4_A(장내 CH4 kg/일) MANURE_A(분뇨 CH4 kg/일) TEMP_S(온도 °C) AMBIENT_CO2(CO2 ppm)

실행
  python3 arduino_bridge.py [포트=8765] [서빙폴더=스크립트 폴더]
"""
import json
import os
import queue
import sys
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

HOST = "0.0.0.0"
DEFAULT_PORT = 8765
STATE_FILE = "bridge_state.json"
MAX_BODY = 64 * 1024  # POST 본문 최대 64KB

latest = {}        # sensor_id -> {"value": float, "ts": int, "mode": str}
devices = {}       # "F1:C1" -> {"state": "on"/"off", "ts": int}
clients = set()    # SSE 클라이언트 큐 (queue.Queue)
lock = threading.Lock()
state_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), STATE_FILE)


def load_state():
    try:
        with open(state_path, "r", encoding="utf-8") as f:
            latest.update(json.load(f))
    except (OSError, ValueError):
        pass


def save_state():
    try:
        with open(state_path, "w", encoding="utf-8") as f:
            json.dump(latest, f, ensure_ascii=False)
    except OSError:
        pass


def broadcast(payload):
    """모든 SSE 클라이언트에 메시지 전송"""
    data = ("data: " + json.dumps(payload, ensure_ascii=False) + "\n\n").encode("utf-8")
    for q in list(clients):
        try:
            q.put_nowait(data)
        except (queue.Full, ValueError):
            clients.discard(q)


def ingest(payload):
    """측정값 저장 + 브로드캐스트. 수신 개수 반환."""
    readings = payload if isinstance(payload, list) else [payload]
    n = 0
    for r in readings:
        if not isinstance(r, dict):
            continue
        sid = str(r.get("sensor", "")).strip().upper()
        if not sid or len(sid) > 32:
            continue
        try:
            value = float(r.get("value"))
        except (TypeError, ValueError):
            continue
        with lock:
            latest[sid] = {"value": value, "ts": int(time.time() * 1000), "mode": str(r.get("mode", "real"))}
        broadcast({"type": "reading", "sensor": sid, "value": value, "mode": str(r.get("mode", "real"))})
        n += 1
    with lock:
        save_state()
    return n


class BridgeHandler(SimpleHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stderr.write("[bridge] " + (fmt % args) + "\n")

    # ── SSE ──────────────────────────────────────────────
    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/events":
            self._serve_events()
        elif path == "/api/latest":
            self._json_response({"ok": True, "readings": list(latest.values()), "count": len(latest)})
        elif path == "/api/health":
            self._json_response({"ok": True, "sensors": len(latest), "clients": len(clients),
                                 "uptime": int(time.time() - self.server.start_time)})
        elif path == "/api/devices":
            self._json_response({"ok": True, "devices": devices})
        else:
            super().do_GET()  # 정적 파일 서빙

    def _serve_events(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        q = queue.Queue(maxsize=64)
        with lock:
            clients.add(q)
        try:
            # 연결 시 기존 최신값 먼저 전송 → 웹앱 즉시 렌더
            with lock:
                snapshot = list(latest.items())
            for sid, rec in snapshot:
                q.put_nowait(("data: " + json.dumps(
                    {"type": "reading", "sensor": sid, "value": rec["value"], "mode": rec["mode"]},
                    ensure_ascii=False) + "\n\n").encode("utf-8"))
            q.put_nowait(b"data: " + json.dumps({"type": "status", "clients": len(clients)}, ensure_ascii=False).encode() + b"\n\n")
            while True:
                try:
                    msg = q.get(timeout=15)  # 15초 무메시지 → 하트비트
                    self.wfile.write(msg)
                    self.wfile.flush()
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            with lock:
                clients.discard(q)

    # ── 측정 수신 / 제어 ──────────────────────────────────
    def do_POST(self):
        path = urlparse(self.path).path
        if path not in ("/api/measure", "/control"):
            self._json_response({"ok": False, "error": "not found"}, status=404)
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            if length > MAX_BODY:
                self._json_response({"ok": False, "error": "body too large"}, status=413)
                return
            body = self.rfile.read(length) if length else b""
            payload = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
            self._json_response({"ok": False, "error": "invalid json"}, status=400)
            return
        if path == "/control":
            did = str(payload.get("device", "")).strip().upper()
            state = str(payload.get("state", "")).strip().lower()
            if not did or len(did) > 32 or state not in ("on", "off"):
                self._json_response({"ok": False, "error": "device/state required (on|off)"}, status=400)
                return
            with lock:
                devices[did] = {"state": state, "ts": int(time.time() * 1000)}
            broadcast({"type": "control", "device": did, "state": state, "echo": True})
            self._json_response({"ok": True, "device": did, "state": state})
            return
        n = ingest(payload)
        self._json_response({"ok": True, "received": n})

    # ── 유틸 ──────────────────────────────────────────────
    def _json_response(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def end_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        super().end_headers()


def main():
    port = int(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_PORT
    serve_dir = os.path.abspath(sys.argv[2]) if len(sys.argv) > 2 else os.path.dirname(os.path.abspath(__file__))
    os.chdir(serve_dir)
    load_state()
    server = ThreadingHTTPServer((HOST, port), BridgeHandler)
    server.daemon_threads = True
    server.start_time = time.time()
    print(f"[bridge] 스마트 목장 게이트웨이 기동 → http://{HOST}:{port}  (서빙: {serve_dir})")
    print(f"[bridge] POST /api/measure · POST /control · GET /api/latest · GET /api/devices · GET /events · 정적 파일 서빙")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[bridge] 종료")


if __name__ == "__main__":
    main()
