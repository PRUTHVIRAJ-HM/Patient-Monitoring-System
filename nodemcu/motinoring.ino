#include <ESP8266WiFi.h>
#include <ESP8266HTTPClient.h>
#include <Wire.h>
#include "MAX30105.h"
#include "spo2_algorithm.h"
#include <OneWire.h>
#include <DallasTemperature.h>

// ================= CHANGE ONLY THESE =================
const char* WIFI_SSID  = "realme P4 Pro 5G";
const char* WIFI_PASS  = "#123456789";
const char* SERVER_URL = "http://10.58.208.9:5000/nodemcu";  // PC Wi-Fi IPv4; update if it changes
// =====================================================

#define ONE_WIRE_BUS D5
#define BUF_LEN 100
#define HIST 5

MAX30105 particleSensor;
OneWire oneWire(ONE_WIRE_BUS);
DallasTemperature tempSensor(&oneWire);
WiFiClient wifiClient;
HTTPClient http;

uint32_t irBuffer[BUF_LEN];
uint32_t redBuffer[BUF_LEN];
int32_t spo2 = 0, heartRate = 0;
int8_t validSPO2 = 0, validHR = 0;

// these values go to BOTH the serial monitor and the website
int outHr = 0, outSpo2 = 0;
float tempC = 0;
bool finger = false;

int hrHist[HIST], spHist[HIST];
byte hrN = 0, spN = 0, hrIdx = 0, spIdx = 0, rejects = 0;
unsigned long fingerSince = 0, lastTemp = 0;

int medianOf(int *a, byte n) {
  int t[HIST];
  for (byte i = 0; i < n; i++) t[i] = a[i];
  for (byte i = 0; i < n; i++)
    for (byte j = i + 1; j < n; j++)
      if (t[j] < t[i]) { int x = t[i]; t[i] = t[j]; t[j] = x; }
  return t[n / 2];
}
void pushHr(int v) { hrHist[hrIdx] = v; hrIdx = (hrIdx + 1) % HIST; if (hrN < HIST) hrN++; outHr = medianOf(hrHist, hrN); }
void pushSp(int v) { spHist[spIdx] = v; spIdx = (spIdx + 1) % HIST; if (spN < HIST) spN++; outSpo2 = medianOf(spHist, spN); }
void resetFilters() { hrN = spN = hrIdx = spIdx = rejects = 0; outHr = outSpo2 = 0; }

void updateTemp() {                       // non-blocking DS18B20
  if (millis() - lastTemp >= 1000) {
    lastTemp = millis();
    float t = tempSensor.getTempCByIndex(0);
    if (t != DEVICE_DISCONNECTED_C && t != 85.0 && t > -20)
      tempC = (tempC == 0) ? t : tempC * 0.7 + t * 0.3;
    tempSensor.requestTemperatures();
  }
}

bool readSample(int i) {
  unsigned long start = millis();
  while (!particleSensor.available()) {
    particleSensor.check();
    updateTemp();
    yield();
    if (millis() - start > 2000) return false;
  }
  redBuffer[i] = particleSensor.getFIFORed();
  irBuffer[i]  = particleSensor.getFIFOIR();
  particleSensor.nextSample();
  return true;
}

void connectWiFi() {
  WiFi.mode(WIFI_STA);
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  Serial.print("Connecting to WiFi");
  unsigned long s = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - s < 20000) { delay(500); Serial.print("."); }
  if (WiFi.status() == WL_CONNECTED) Serial.println("\nWiFi OK, ESP IP: " + WiFi.localIP().toString());
  else Serial.println("\nWiFi FAILED");
}

int sendData(float tempF) {
  if (WiFi.status() != WL_CONNECTED) { WiFi.reconnect(); return -100; }
  if (!http.begin(wifiClient, SERVER_URL)) return -101;
  http.setTimeout(1500);
  http.addHeader("Content-Type", "application/json");
  String json = "{\"heartRate\":" + String(outHr) +
                ",\"spo2\":" + String(outSpo2) +
                ",\"temperature\":" + String(tempF, 1) +
                ",\"finger\":" + (finger ? "true" : "false") + "}";
  int code = http.POST(json);
  http.end();
  return code;
}

void setup() {
  Serial.begin(115200);
  delay(1000);
  Serial.println("\n=== BOOT OK ===");
  Wire.begin(D2, D1);

  tempSensor.begin();
  tempSensor.setWaitForConversion(false);
  tempSensor.requestTemperatures();
  Serial.printf("DS18B20 devices found: %d\n", tempSensor.getDeviceCount());

  if (!particleSensor.begin(Wire, I2C_SPEED_FAST)) {
    while (1) { Serial.println("MAX30102 NOT FOUND - check SDA=D2, SCL=D1, 3.3V, GND"); delay(2000); }
  }
  particleSensor.setup(60, 4, 2, 100, 411, 4096);   // 25 samples/sec
  Serial.println("MAX30102 OK");

  connectWiFi();
  http.setReuse(true);

  Serial.println("Collecting first samples (about 4 s)...");
  for (int i = 0; i < BUF_LEN; i++) if (!readSample(i)) { irBuffer[i] = 0; redBuffer[i] = 0; }
  Serial.println("Ready. Place finger lightly and keep still.");
}

void loop() {
  for (int i = 25; i < BUF_LEN; i++) {            // keep newest 75, read 25 new (~1 s)
    redBuffer[i - 25] = redBuffer[i];
    irBuffer[i - 25]  = irBuffer[i];
  }
  for (int i = 75; i < BUF_LEN; i++) {
    if (!readSample(i)) { Serial.println("No samples from MAX30102 - check wiring/power"); return; }
  }

  finger = irBuffer[BUF_LEN - 1] > 50000;

  if (finger) {
    if (fingerSince == 0) fingerSince = millis();
    maxim_heart_rate_and_oxygen_saturation(irBuffer, BUF_LEN, redBuffer,
                                           &spo2, &validSPO2, &heartRate, &validHR);
    if (millis() - fingerSince > 5000) {          // skip unstable first 5 s
      if (validHR && heartRate > 45 && heartRate < 150) {
        if (hrN < 3 || abs(heartRate - outHr) <= 20) { pushHr(heartRate); rejects = 0; }
        else if (++rejects >= 4) { resetFilters(); pushHr(heartRate); }
      }
      if (validSPO2 && spo2 >= 85 && spo2 <= 100) pushSp(spo2);
    }
  } else {
    fingerSince = 0;
    resetFilters();
  }

  // temperature in °F, rounded once, used for BOTH serial and website
  float tempF = 0;
  if (tempC > 0) tempF = roundf((tempC * 9.0 / 5.0 + 32.0) * 10.0) / 10.0;

  int code = sendData(tempF);

  Serial.printf("HR: %d bpm | SpO2: %d %% | Temp: %.1f F | Finger: %s | Website: %s\n",
                outHr, outSpo2, tempF, finger ? "YES" : "NO",
                code == 200 ? "OK" : String(code).c_str());
}