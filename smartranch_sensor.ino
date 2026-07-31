/*
 * 스마트 목장 센서 노드 — ESP32
 * ============================================================
 * 계측 → 아두이노 브릿지(arduino_bridge.py) → 웹앱(index.html) 자동 반영
 *
 * 센서 ID는 index.html 의 SENSOR_DEFS 와 동일해야 합니다.
 *   ELEC_M      전력 누적량      [kWh]   (실제: 펄스 계량기)
 *   FUEL_M      경유 누적량      [L]     (실제: 유량계 펄스)
 *   FEED_M      사료 누적량      [kg]    (실제: 로드셀/호퍼)
 *   TRUCK_G     수송 누적 거리   [km]    (실제: GPS 모듈)
 *   CH4_A       장내발효 CH4     [kg/일] (모델 추정 — 대체 가능)
 *   MANURE_A    분뇨관리 CH4     [kg/일] (모델 추정 — 대체 가능)
 *   TEMP_S      외기 온도        [°C]    (실제: DHT22)
 *   AMBIENT_CO2 대기 CO2         [ppm]   (실제: MH-Z19/MQ-135)
 *
 * 하드웨어 연결 (기본 배선)
 *   GPIO 4   → DHT22 데이터핀        (온·습도)
 *   GPIO 18  → 전력 계량기 펄스 출력  (S0, 3200 pulse/kWh 예시)
 *   GPIO 19  → 경유 유량계 펄스 출력  (1000 pulse/L 예시)
 *
 * 필요 라이브러리 (Arduino IDE 라이브러리 매니저)
 *   - DHT sensor library by Adafruit
 *   - WiFi / HTTPClient (ESP32 보드팩 내장)
 */
#include <WiFi.h>
#include <HTTPClient.h>
#include <DHT.h>

/* ── 설정 ─────────────────────────────────────────────── */
const char* WIFI_SSID   = "YOUR_WIFI_SSID";      // ← 변경
const char* WIFI_PASS   = "YOUR_WIFI_PASSWORD";  // ← 변경
const char* BRIDGE_HOST = "192.168.0.10";        // ← 브릿지 실행 PC IP
const int   BRIDGE_PORT = 8765;

#define DHTPIN 4
#define DHTTYPE DHT22
DHT dht(DHTPIN, DHTTYPE);

// 펄스 계량 핀 (인터럽트)
#define ELEC_PULSE_PIN 18
#define FUEL_PULSE_PIN 19

// 펄스당 계측량 (계량기 사양에 맞게 조정)
const float ELEC_KWH_PER_PULSE = 1.0 / 3200.0;  // 3200 pulse = 1 kWh
const float FUEL_L_PER_PULSE   = 1.0 / 1000.0;   // 1000 pulse = 1 L

// 측정 주기
const unsigned long SEND_INTERVAL_MS = 10000;    // 10초마다 전송

/* ── 전역 상태 ────────────────────────────────────────── */
volatile unsigned long elecPulses = 0;
volatile unsigned long fuelPulses = 0;
unsigned long lastSend = 0;
float lastTemp = 24.0, lastHum = 55.0;

void IRAM_ATTR onElecPulse() { elecPulses++; }
void IRAM_ATTR onFuelPulse() { fuelPulses++; }

// JSON 전송용 소형 버퍼
char buf[512];

void setup() {
  Serial.begin(115200);
  pinMode(ELEC_PULSE_PIN, INPUT_PULLUP);
  pinMode(FUEL_PULSE_PIN, INPUT_PULLUP);
  attachInterrupt(digitalPinToInterrupt(ELEC_PULSE_PIN), onElecPulse, FALLING);
  attachInterrupt(digitalPinToInterrupt(FUEL_PULSE_PIN), onFuelPulse, FALLING);
  dht.begin();

  WiFi.mode(WIFI_STA);
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  Serial.print("[sensor] WiFi 연결 중");
  while (WiFi.status() != WL_CONNECTED) {
    delay(400); Serial.print(".");
    if (millis() > 20000) { // 20초 초과 시 재시도
      Serial.println("\n[sensor] WiFi 실패 → 10초 후 재시도");
      ESP.restart();
    }
  }
  Serial.println("\n[sensor] 연결됨, IP=" + WiFi.localIP().toString());
}

void loop() {
  unsigned long now = millis();
  if (now - lastSend < SEND_INTERVAL_MS) return;
  lastSend = now;

  // DHT22 온·습도 (TEMP_S + 참고용 습도)
  float t = dht.readTemperature();
  float h = dht.readHumidity();
  if (isnan(t)) t = lastTemp; else lastTemp = t;
  if (isnan(h)) h = lastHum;  else lastHum = h;

  // 펄스 누적분 → 누적량 (전송 후 카운터 초기화)
  noInterrupts();
  unsigned long eP = elecPulses, fP = fuelPulses;
  elecPulses = 0; fuelPulses = 0;
  interrupts();

  float elecKwh = eP * ELEC_KWH_PER_PULSE;   // 이번 주기 전력 [kWh]
  float fuelL   = fP * FUEL_L_PER_PULSE;     // 이번 주기 경유 [L]

  // 모델 추정값 (실제 센서 연결 시 교체)
  //  - CH4_A: 두수 기준 장내발효 추정 (kg CH4/일)
  //  - MANURE_A: 분뇨 온도·pH 기반 추정 (kg CH4/일)
  //  - AMBIENT_CO2: MH-Z19 CO2 센서 ppm 값으로 교체 권장
  float ch4Enteric = 54.2;      // 예: 520두 기준 산정치
  float ch4Manure  = 14.9;
  float co2Ppm     = 421.0;
  float feedKg     = 0;         // 로드셀/호퍼 연결 시 누적 kg
  float truckKm    = 0;         // GPS 모듈 연결 시 주행 km

  // 전송 JSON (브릿지 POST /api/measure — 배열 형식)
  int n = snprintf(buf, sizeof(buf),
    "[{\"sensor\":\"ELEC_M\",\"value\":%.4f},"
    "{\"sensor\":\"FUEL_M\",\"value\":%.4f},"
    "{\"sensor\":\"FEED_M\",\"value\":%.3f},"
    "{\"sensor\":\"TRUCK_G\",\"value\":%.3f},"
    "{\"sensor\":\"CH4_A\",\"value\":%.2f},"
    "{\"sensor\":\"MANURE_A\",\"value\":%.2f},"
    "{\"sensor\":\"TEMP_S\",\"value\":%.1f},"
    "{\"sensor\":\"AMBIENT_CO2\",\"value\":%.0f}]",
    elecKwh, fuelL, feedKg, truckKm, ch4Enteric, ch4Manure, t, co2Ppm);

  if (n <= 0 || n >= (int)sizeof(buf)) {
    Serial.println("[sensor] JSON 버퍼 오버플로 — 전송 생략");
    return;
  }

  if (WiFi.status() != WL_CONNECTED) {
    Serial.println("[sensor] WiFi 끊김 — 전송 생략");
    return;
  }

  HTTPClient http;
  String url = String("http://") + BRIDGE_HOST + ":" + BRIDGE_PORT + "/api/measure";
  http.begin(url);
  http.addHeader("Content-Type", "application/json");
  int code = http.POST(buf);
  if (code == 200) {
    Serial.printf("[sensor] 전송 OK: %d바이트 (전력 %.3f kWh, 경유 %.3f L, 온도 %.1f°C)\n",
                  n, elecKwh, fuelL, t);
  } else {
    Serial.printf("[sensor] 전송 실패: HTTP %d\n", code);
  }
  http.end();
}
