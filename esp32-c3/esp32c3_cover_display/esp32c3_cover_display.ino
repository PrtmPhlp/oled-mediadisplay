#include <Arduino.h>
#include <WiFi.h>
#include <WebServer.h>
#include <ElegantOTA.h>
#include <PubSubClient.h>
#include <U8g2lib.h>
#include <Wire.h>
#include <esp_wifi.h>
#include <math.h>
#include <stdarg.h>

#include "credentials.h"

#ifdef MQTT_VISUALIZER_TOPIC
constexpr const char *VISUALIZER_TOPIC = MQTT_VISUALIZER_TOPIC;
#else
constexpr const char *VISUALIZER_TOPIC = "iotstack/shairport/visualizer";
#endif

constexpr uint32_t DISPLAY_TIMEOUT_MS = 5UL * 60UL * 1000UL;  // 5min
constexpr uint32_t VISUALIZER_STALE_MS = 250;
constexpr uint32_t VISUALIZER_SOURCE_STALE_MS = 400;
constexpr uint32_t VISUALIZER_SUBSCRIBE_DRAIN_MS = 800;
constexpr uint32_t VISUALIZER_RENDER_INTERVAL_MS = 33;
constexpr uint32_t VISUALIZER_DIAG_INTERVAL_MS = 5000;
constexpr uint32_t VISUALIZER_GAP_WARN_MS = 150;
constexpr uint8_t VISUALIZER_SOURCE_RESYNC_DROPS = 50;
constexpr uint8_t VISUALIZER_BIN_COUNT = 16;
constexpr uint8_t VISUALIZER_MAX_VALUE = 63;
constexpr uint8_t VISUALIZER_NOISE_FLOOR = 2;
constexpr uint16_t VISUALIZER_JSON_BUFFER_SIZE = 512;
constexpr int16_t VISUALIZER_VALUE_SCALE = 16;
constexpr uint8_t VISUALIZER_ATTACK_NUM = 13;
constexpr uint8_t VISUALIZER_RELEASE_NUM = 4;
// ESP32-C3 I2C pins
constexpr int I2C_SDA_PIN = 8;
constexpr int I2C_SCL_PIN = 9;

constexpr uint16_t MQTT_BUFFER_SIZE = 4096;  // mono bitmap payload is small
constexpr uint16_t LOG_BUFFER_SIZE = 192;
constexpr uint8_t COVER_BYTES_PER_ROW = (48 + 7) / 8;
constexpr uint16_t COVER_BITMAP_BYTES = COVER_BYTES_PER_ROW * 48;

// Layout
constexpr uint8_t TEXT_MARGIN_X = 48 + 4;
constexpr uint8_t ARTIST_Y = 14;
constexpr uint8_t TITLE_Y = 26;
constexpr uint8_t TITLE_Y2 = 36;  // Second Title-Row
constexpr uint8_t TITLE_Y3 = 46;  // Third Title-Row
constexpr uint8_t PAUSED_Y = 56;
constexpr uint8_t X_OFFSET = 2;

// GY-512 (MPU-6050) vibration / knock detection
constexpr uint8_t MPU6050_ADDR = 0x68;
constexpr float KNOCK_THRESHOLD_G = 0.26f;
constexpr uint32_t KNOCK_COOLDOWN_MS = 1000;
constexpr uint32_t MOTION_OFF_DELAY_MS = 10000;  // 5s after last knock -> OFF
constexpr uint32_t MOTION_POLL_INTERVAL_MS = 20;
constexpr uint16_t CALIBRATION_SAMPLES = 200;

WiFiClient wifiClient;
PubSubClient mqttClient(wifiClient);
WebServer otaServer(80);  // Web server for ElegantOTA
// 180 degree rotated
U8G2_SSD1309_128X64_NONAME2_F_HW_I2C u8g2(U8G2_R2);
// Cover buffers
static uint8_t coverBitmap[(48 * 48) / 8];
static bool coverAvailable = false;
static bool needsRedraw = true;
static bool displaySleeping = false;

// Metadata
static String currentArtist;
static String currentTitle;
static uint32_t lastActivityMs = 0;
static bool playbackActive = false;
static bool visualizerMutedUntilPlayback = true;
static bool coverPending = false;
static uint32_t coverPendingSince = 0;

// MQTT toggle
static bool displayRemoteEnabled = true;

enum DisplayView : uint8_t {
  VIEW_MEDIA,
  VIEW_VISUALIZER
};

static DisplayView activeView = VIEW_MEDIA;

// Visualizer
static char visualizerJsonBuffer[VISUALIZER_JSON_BUFFER_SIZE];
static char pendingVisualizerLog[LOG_BUFFER_SIZE];
static uint8_t visualizerTargetBins[VISUALIZER_BIN_COUNT] = {0};
static int16_t visualizerDisplayBins[VISUALIZER_BIN_COUNT] = {0};
static uint8_t visualizerRms = 0;
static uint8_t visualizerPeak = 0;
static uint32_t visualizerLastPayloadMs = 0;
static bool visualizerFrameVisible = false;
static bool visualizerFrameDirty = false;
static bool visualizerAnimating = false;
static bool visualizerSubscribed = false;
static bool pendingVisualizerLogAvailable = false;
static uint8_t visualizerConsecutiveStaleSourceDrops = 0;
static uint32_t visualizerLastRenderMs = 0;
static uint32_t visualizerSubscribeDrainUntilMs = 0;
static bool visualizerPayloadHasSeq = false;
static int32_t visualizerPayloadSeq = -1;
static bool visualizerPayloadHasTs = false;
static int64_t visualizerPayloadSourceMs = 0;
static bool visualizerClockOffsetSet = false;
static int64_t visualizerClockOffsetMs = 0;
static uint32_t visualizerLastStaleDropLogMs = 0;
static uint32_t visualizerDiagPackets = 0;
static uint32_t visualizerDiagSeqDrops = 0;
static uint32_t visualizerDiagSlowFrames = 0;
static uint32_t visualizerDiagStaleSourceDrops = 0;
static uint32_t visualizerDiagMaxGapMs = 0;
static uint32_t visualizerLastArrivalMs = 0;
static uint32_t visualizerLastDiagMs = 0;
static int32_t visualizerLastSeq = -1;

// MPU-6050 motion state
static float baseAx = 0, baseAy = 0, baseAz = 0;
static bool motionSensorAvailable = false;
static bool motionPublished = false;
static bool motionPublishPending = false;
static uint32_t motionLastKnockMs = 0;
static uint32_t motionLastTriggerMs = 0;
static uint32_t motionLastPollMs = 0;
static bool motionDiscoverySent = false;

void ensureWifi();
void ensureMqtt();
void configureWifiRadio();
void refreshDisplay();
void updateDisplayPower(bool wake);
void flushPendingVisualizerLog();
void handleCoverMonoPayload(const uint8_t *payload, size_t length);
void handleArtistPayload(const uint8_t *payload, size_t length);
void handleTitlePayload(const uint8_t *payload, size_t length);
void handlePlaybackEvent(bool started);
void handleDisplayControlPayload(const uint8_t *payload, size_t length);
void handleViewControlPayload(const uint8_t *payload, size_t length);
void handleVisualizerPayload(const uint8_t *payload, size_t length);
void publishDisplayState();
void publishViewDiscovery();
void publishViewState();
String truncateTextToWidth(const String &value, int maxWidth);
void splitTextIntoLines(const String &text, int maxWidth, String &line1, String &line2);
bool isVowel(char c);
void logPayloadPreview(const uint8_t *payload, size_t length);
void drawMediaView();
void drawVisualizerView(uint32_t now);
void drawVisualizerTitle();
void drawVisualizerBars(bool audioLive);
void drawVisualizerPill(uint8_t x, uint8_t top, uint8_t width, uint8_t height);
uint8_t visualizerTargetValue(uint8_t index, bool audioLive);
void clearVisualizerLevels(bool blankDisplay = false);
void blankVisualizerDisplay();
void resetVisualizerLiveTiming();
void syncVisualizerSubscription();
bool parseVisualizerPayload(const uint8_t *payload, size_t length);
bool parseJsonIntField(const char *json, const char *field, int &value);
bool parseJsonTimestampMillisField(const char *json, const char *field, int64_t &value);
const char *findJsonField(const char *json, const char *field);
bool topicEndsWith(const char *topic, const char *suffix);
void recordVisualizerDiagnostics(uint32_t now);
void queueVisualizerLogf(const char *format, ...);
bool readAccel(int16_t &ax, int16_t &ay, int16_t &az);
bool initMPU6050();
void calibrateBaseline();
void pollMotionSensor();
void publishMotionDiscovery();
void publishMotionState(bool active, bool force = false);
void logLine(const char *message);
void logf(const char *format, ...);

void logLine(const char *message) {
  Serial.println(message);

  if (!mqttClient.connected()) {
    return;
  }

  const String topic = String(MQTT_TOPIC_BASE) + "/debug/log";
  mqttClient.publish(topic.c_str(), message, false);
}

void logf(const char *format, ...) {
  char message[LOG_BUFFER_SIZE];

  va_list args;
  va_start(args, format);
  vsnprintf(message, sizeof(message), format, args);
  va_end(args);

  logLine(message);
}

void setup() {
  Serial.begin(115200);
  delay(100);

  Wire.begin(I2C_SDA_PIN, I2C_SCL_PIN);
  Wire.setClock(400000);

  motionSensorAvailable = initMPU6050();
  if (motionSensorAvailable) {
    logLine("MPU-6050 initialized");
    calibrateBaseline();
  } else {
    logLine("MPU-6050 init FAILED - knock detection disabled");
  }

  u8g2.begin();
  u8g2.setContrast(255);
  u8g2.setPowerSave(0);
  u8g2.enableUTF8Print();
  u8g2.clearBuffer();
  u8g2.sendBuffer();

  // WiFi stability optimizations
  WiFi.persistent(false);
  WiFi.setAutoReconnect(true);
  WiFi.mode(WIFI_STA);
  configureWifiRadio();

  // MQTT
  mqttClient.setServer(MQTT_HOST, MQTT_PORT);
  mqttClient.setKeepAlive(15);
  mqttClient.setSocketTimeout(2);
  if (!mqttClient.setBufferSize(MQTT_BUFFER_SIZE)) {
    logLine("MQTT buffer allocation failed");
  } else {
    logf("MQTT buffer size: %u bytes", MQTT_BUFFER_SIZE);
  }
  mqttClient.setCallback([](char *topic, uint8_t *payload, unsigned int length) {
    if (topicEndsWith(topic, "/cover_mono")) {
      handleCoverMonoPayload(payload, length);
    } else if (topicEndsWith(topic, "/artist")) {
      handleArtistPayload(payload, length);
    } else if (topicEndsWith(topic, "/title")) {
      handleTitlePayload(payload, length);
    } else if (topicEndsWith(topic, "/play_start") || topicEndsWith(topic, "/play_resume")) {
      handlePlaybackEvent(true);
    } else if (topicEndsWith(topic, "/play_end")) {
      handlePlaybackEvent(false);
    } else if (topicEndsWith(topic, "/display/set")) {
      handleDisplayControlPayload(payload, length);
    } else if (topicEndsWith(topic, "/view/set")) {
      handleViewControlPayload(payload, length);
    } else if (strcmp(topic, VISUALIZER_TOPIC) == 0 || topicEndsWith(topic, "/visualizer")) {
      handleVisualizerPayload(payload, length);
    }
  });

  ensureWifi();
  ensureMqtt();

  // Publish clean OFF state on boot
  if (mqttClient.connected()) {
    publishMotionState(false, true);
    logLine("Motion: OFF (boot)");
  }

  lastActivityMs = millis();

  // Start ElegantOTA web server
  otaServer.on("/", []() {
    otaServer.send(200, "text/plain", "ESP32-C3 Mediadisplay - OTA: http://" + WiFi.localIP().toString() + "/update");
  });
  ElegantOTA.begin(&otaServer);
  otaServer.begin();
  logf("ElegantOTA ready at http://%s/update", WiFi.localIP().toString().c_str());
}

void loop() {
  pollMotionSensor();

  ensureWifi();
  ensureMqtt();
  mqttClient.loop();
  flushPendingVisualizerLog();
  otaServer.handleClient();
  ElegantOTA.loop();

  const uint32_t now = millis();
  const bool timedOut = (now - lastActivityMs) > DISPLAY_TIMEOUT_MS;
  if (coverPending && (now - coverPendingSince) > 6000) {
    coverPending = false;
    needsRedraw = true;
  }

  const bool shouldBeAwake = displayRemoteEnabled && !timedOut;
  updateDisplayPower(shouldBeAwake);
  syncVisualizerSubscription();

  if (activeView == VIEW_VISUALIZER && visualizerFrameVisible && visualizerLastPayloadMs != 0 &&
      (now - visualizerLastPayloadMs) > VISUALIZER_STALE_MS) {
    clearVisualizerLevels(true);
    logLine("Visualizer blank: stale");
    needsRedraw = false;
  }

  if (activeView == VIEW_VISUALIZER && displayRemoteEnabled && !displaySleeping &&
      (visualizerFrameDirty || visualizerAnimating) &&
      (now - visualizerLastRenderMs) >= VISUALIZER_RENDER_INTERVAL_MS) {
    drawVisualizerView(now);
    needsRedraw = false;
  }

  if (shouldBeAwake && needsRedraw) {
    refreshDisplay();
    needsRedraw = false;
  }

  delay(1);
}

void ensureWifi() {
  static uint32_t lastWifiAttempt = 0;
  static uint8_t wifiFailCount = 0;
  static bool wifiConnecting = false;
  static bool wasConnected = false;
  const uint32_t now = millis();

  if (WiFi.status() == WL_CONNECTED) {
    if (!wasConnected) {
      logf("Wi-Fi connected, IP: %s", WiFi.localIP().toString().c_str());
      logf("WiFi RSSI: %d dBm", WiFi.RSSI());
    }
    wifiFailCount = 0;
    wifiConnecting = false;
    wasConnected = true;
    return;
  }
  wasConnected = false;

  if (wifiConnecting) {
    if (now - lastWifiAttempt < 15000) {
      return;
    }
    logLine("Wi-Fi connect timeout");
    wifiConnecting = false;
  } else if (now - lastWifiAttempt < 3000) {
    return;
  }
  lastWifiAttempt = now;

  // After multiple failures, do a full WiFi reset
  if (wifiFailCount >= 5) {
    logLine("WiFi: Too many failures, resetting WiFi stack...");
    WiFi.disconnect(true);
    WiFi.mode(WIFI_OFF);
    WiFi.mode(WIFI_STA);
    configureWifiRadio();
    wifiFailCount = 0;
    wifiConnecting = false;
  }

  logf("Connecting to Wi-Fi %s...", WIFI_SSID);
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  wifiConnecting = true;
  wifiFailCount++;
  logLine("Wi-Fi connect started");
}

void configureWifiRadio() {
  WiFi.setSleep(false);
  WiFi.setTxPower(WIFI_POWER_19_5dBm);  // Max TX
  esp_wifi_set_ps(WIFI_PS_NONE);
}

void flushPendingVisualizerLog() {
  if (!pendingVisualizerLogAvailable || !mqttClient.connected()) {
    return;
  }

  pendingVisualizerLogAvailable = false;
  logLine(pendingVisualizerLog);
}

void ensureMqtt() {
  if (mqttClient.connected()) {
    return;
  }

  static uint32_t lastMqttAttempt = 0;
  const uint32_t now = millis();

  if (now - lastMqttAttempt < 5000) {
    return;
  }
  lastMqttAttempt = now;

  if (WiFi.status() != WL_CONNECTED) {
    logLine("MQTT: WiFi not connected, skipping");
    return;
  }

  logLine("Connecting to MQTT...");
  if (mqttClient.connect("esp32c3-cover", MQTT_USER, MQTT_PASS)) {
    logf("MQTT connected, remote logs on %s/debug/log", MQTT_TOPIC_BASE);
    const String base = MQTT_TOPIC_BASE;
    mqttClient.subscribe((base + "/cover_mono").c_str());
    mqttClient.subscribe((base + "/title").c_str());
    mqttClient.subscribe((base + "/artist").c_str());
    mqttClient.subscribe((base + "/track_id").c_str());
    mqttClient.subscribe((base + "/play_start").c_str());
    mqttClient.subscribe((base + "/play_end").c_str());
    mqttClient.subscribe((base + "/play_resume").c_str());
    mqttClient.subscribe((base + "/display/set").c_str());
    mqttClient.subscribe((base + "/view/set").c_str());
    mqttClient.subscribe("iotstack/shairport/view/set");
    visualizerSubscribed = false;
    syncVisualizerSubscription();
    publishDisplayState();
    publishViewDiscovery();
    publishViewState();
    publishMotionDiscovery();
    publishMotionState(motionPublished, true);
  } else {
    logf("MQTT connect failed, rc=%d (retry in 5s)", mqttClient.state());
  }
}

void syncVisualizerSubscription() {
  if (!mqttClient.connected()) {
    visualizerSubscribed = false;
    return;
  }

  const bool shouldSubscribe = activeView == VIEW_VISUALIZER && displayRemoteEnabled && !displaySleeping;
  if (shouldSubscribe && !visualizerSubscribed) {
    resetVisualizerLiveTiming();
    clearVisualizerLevels(true);
    visualizerSubscribeDrainUntilMs = millis() + VISUALIZER_SUBSCRIBE_DRAIN_MS;
    mqttClient.subscribe(VISUALIZER_TOPIC);
    visualizerSubscribed = true;
    logLine("Visualizer MQTT subscribed");
  } else if (!shouldSubscribe && visualizerSubscribed) {
    mqttClient.unsubscribe(VISUALIZER_TOPIC);
    visualizerSubscribed = false;
    clearVisualizerLevels(activeView == VIEW_VISUALIZER);
    logLine("Visualizer MQTT unsubscribed");
  }
}

bool readAccel(int16_t &ax, int16_t &ay, int16_t &az) {
  Wire.beginTransmission(MPU6050_ADDR);
  Wire.write(0x3B);
  if (Wire.endTransmission(false) != 0) return false;
  Wire.requestFrom(MPU6050_ADDR, (uint8_t)6);
  if (Wire.available() < 6) return false;
  ax = (Wire.read() << 8) | Wire.read();
  ay = (Wire.read() << 8) | Wire.read();
  az = (Wire.read() << 8) | Wire.read();
  return true;
}

bool initMPU6050() {
  Wire.beginTransmission(MPU6050_ADDR);
  Wire.write(0x6B);
  Wire.write(0x00);
  if (Wire.endTransmission(true) != 0) return false;

  // Accel range +-2g (16384 LSB/g)
  Wire.beginTransmission(MPU6050_ADDR);
  Wire.write(0x1C);
  Wire.write(0x00);
  Wire.endTransmission(true);

  // DLPF ~44 Hz
  Wire.beginTransmission(MPU6050_ADDR);
  Wire.write(0x1A);
  Wire.write(0x03);
  Wire.endTransmission(true);

  return true;
}

void calibrateBaseline() {
  Serial.printf("Calibrating baseline (%u samples)...\n", CALIBRATION_SAMPLES);
  float sx = 0, sy = 0, sz = 0;
  uint16_t good = 0;
  for (uint16_t i = 0; i < CALIBRATION_SAMPLES; i++) {
    int16_t ax, ay, az;
    if (readAccel(ax, ay, az)) {
      sx += ax / 16384.0f;
      sy += ay / 16384.0f;
      sz += az / 16384.0f;
      good++;
    }
    delay(5);
  }
  if (good > 0) {
    baseAx = sx / good;
    baseAy = sy / good;
    baseAz = sz / good;
  }
  Serial.printf("Baseline: ax=%.3f ay=%.3f az=%.3f g\n", baseAx, baseAy, baseAz);
}

void publishMotionDiscovery() {
  if (!mqttClient.connected()) return;

  const String discoveryTopic = "homeassistant/binary_sensor/esp32c3_motion/config";
  const String stateTopic = String(MQTT_TOPIC_BASE) + "/motion/state";

  String payload = "{";
  payload += "\"name\":\"ESP32-C3 Motion\",";
  payload += "\"unique_id\":\"esp32c3_motion_mpu6050\",";
  payload += "\"state_topic\":\"" + stateTopic + "\",";
  payload += "\"device_class\":\"vibration\",";
  payload += "\"payload_on\":\"ON\",";
  payload += "\"payload_off\":\"OFF\",";
  payload += "\"device\":{";
  payload += "\"identifiers\":[\"esp32c3_cover\"],";
  payload += "\"name\":\"ESP32-C3 Mediadisplay\",";
  payload += "\"manufacturer\":\"Espressif\",";
  payload += "\"model\":\"ESP32-C3 Super Mini\"";
  payload += "}";
  payload += "}";

  mqttClient.publish(discoveryTopic.c_str(), payload.c_str(), true);
  motionDiscoverySent = true;
  Serial.println("Motion HA discovery published");
}

void publishMotionState(bool active, bool force) {
  const char *state = active ? "ON" : "OFF";

  if (!force && motionPublished == active && !motionPublishPending) {
    return;
  }

  motionPublished = active;
  if (!mqttClient.connected()) {
    motionPublishPending = true;
    return;
  }

  const String topic = String(MQTT_TOPIC_BASE) + "/motion/state";
  mqttClient.publish(topic.c_str(), state, true);
  motionPublishPending = false;
  Serial.printf("Motion: %s\n", state);
}

void pollMotionSensor() {
  if (!motionSensorAvailable) return;

  if (motionPublishPending && mqttClient.connected()) {
    publishMotionState(motionPublished, true);
  }

  const uint32_t now = millis();
  if (now - motionLastPollMs < MOTION_POLL_INTERVAL_MS) {
    return;
  }
  motionLastPollMs = now;

  int16_t ax, ay, az;
  if (!readAccel(ax, ay, az)) return;

  const float gx = ax / 16384.0f - baseAx;
  const float gy = ay / 16384.0f - baseAy;
  const float gz = az / 16384.0f - baseAz;
  const float delta = sqrtf(gx * gx + gy * gy + gz * gz);

  // Knock detected
  if (delta >= KNOCK_THRESHOLD_G && (now - motionLastKnockMs) >= KNOCK_COOLDOWN_MS) {
    motionLastKnockMs = now;
    motionLastTriggerMs = now;
    Serial.printf("Knock detected (delta=%.3fg)\n", delta);

    if (motionPublished && mqttClient.connected()) {
      publishMotionState(false, true);
    }
    publishMotionState(true, true);
  }

  // Auto-OFF after delay
  if (motionPublished && (now - motionLastTriggerMs) >= MOTION_OFF_DELAY_MS) {
    publishMotionState(false, true);
  }
}

void handleCoverMonoPayload(const uint8_t *payload, size_t length) {
  if (length == 2 && payload[0] == '-' && payload[1] == '-') {
    return;
  }
  if (length != COVER_BITMAP_BYTES) {
    Serial.printf("Cover mono wrong size: %u bytes\n", static_cast<unsigned>(length));
    return;
  }

  memcpy(coverBitmap, payload, COVER_BITMAP_BYTES);
  coverAvailable = true;
  coverPending = false;
  playbackActive = true;
  needsRedraw = true;
  lastActivityMs = millis();
  Serial.printf("Cover mono received (%u bytes)\n", COVER_BITMAP_BYTES);
}

void handleArtistPayload(const uint8_t *payload, size_t length) {
  String newArtist((const char *)payload, length);
  newArtist.trim();
  if (newArtist != currentArtist) {
    currentArtist = newArtist;
    needsRedraw = true;
    Serial.printf("Artist: %s\n", currentArtist.c_str());
  }
  lastActivityMs = millis();
  playbackActive = true;
}

void handleTitlePayload(const uint8_t *payload, size_t length) {
  String newTitle((const char *)payload, length);
  newTitle.trim();
  if (newTitle != currentTitle) {
    currentTitle = newTitle;
    needsRedraw = true;
    Serial.printf("Title: %s\n", currentTitle.c_str());
  }
  lastActivityMs = millis();
  playbackActive = true;
}

void handlePlaybackEvent(bool started) {
  playbackActive = started;
  if (started) {
    visualizerMutedUntilPlayback = false;
    lastActivityMs = millis();
    Serial.println("Playback started");
  } else {
    visualizerMutedUntilPlayback = true;
    clearVisualizerLevels(true);
    needsRedraw = false;
    Serial.println("Playback ended");
  }
}

void handleDisplayControlPayload(const uint8_t *payload, size_t length) {
  String cmd((const char *)payload, length);
  cmd.trim();
  cmd.toUpperCase();

  bool newState = displayRemoteEnabled;
  if (cmd == "ON" || cmd == "1" || cmd == "TRUE") {
    newState = true;
  } else if (cmd == "OFF" || cmd == "0" || cmd == "FALSE") {
    newState = false;
  }

  if (newState != displayRemoteEnabled) {
    displayRemoteEnabled = newState;
    Serial.printf("MQTT Set: %s\n", displayRemoteEnabled ? "ON" : "OFF");
    if (displayRemoteEnabled) {
      lastActivityMs = millis();
      needsRedraw = true;
    }

    publishDisplayState();
    syncVisualizerSubscription();
  }
}

void handleViewControlPayload(const uint8_t *payload, size_t length) {
  String cmd((const char *)payload, length);
  cmd.trim();
  cmd.toUpperCase();

  DisplayView newView = activeView;
  if (cmd == "ON" || cmd == "1" || cmd == "TRUE" || cmd == "VISUALIZER" || cmd == "VIZ" || cmd == "EQ") {
    newView = VIEW_VISUALIZER;
  } else if (cmd == "OFF" || cmd == "0" || cmd == "FALSE" || cmd == "MEDIA" || cmd == "COVER" || cmd == "NOWPLAYING") {
    newView = VIEW_MEDIA;
  }

  if (newView != activeView) {
    activeView = newView;
    lastActivityMs = millis();
    needsRedraw = true;
    Serial.printf("MQTT View: %s\n", activeView == VIEW_VISUALIZER ? "VISUALIZER" : "MEDIA");
    syncVisualizerSubscription();
  }

  publishViewState();
}

void handleVisualizerPayload(const uint8_t *payload, size_t length) {
  if (activeView != VIEW_VISUALIZER || !displayRemoteEnabled || displaySleeping) {
    return;
  }

  if (!parseVisualizerPayload(payload, length)) {
    Serial.println("Visualizer payload parse failed");
    return;
  }

  const uint32_t now = millis();

  if (visualizerSubscribeDrainUntilMs != 0) {
    if (static_cast<int32_t>(now - visualizerSubscribeDrainUntilMs) < 0) {
      clearVisualizerLevels(true);
      return;
    }

    visualizerSubscribeDrainUntilMs = 0;
    visualizerClockOffsetSet = false;
    visualizerClockOffsetMs = 0;
    visualizerConsecutiveStaleSourceDrops = 0;
    visualizerLastArrivalMs = 0;
    visualizerLastSeq = -1;
    visualizerDiagPackets = 0;
    visualizerDiagSeqDrops = 0;
    visualizerDiagSlowFrames = 0;
    visualizerDiagStaleSourceDrops = 0;
    visualizerDiagMaxGapMs = 0;
    visualizerLastDiagMs = 0;
  }

  visualizerLastPayloadMs = now;
  recordVisualizerDiagnostics(now);

  if (visualizerPayloadHasTs) {
    const int64_t observedOffsetMs = static_cast<int64_t>(now) - visualizerPayloadSourceMs;
    if (!visualizerClockOffsetSet || observedOffsetMs < visualizerClockOffsetMs) {
      visualizerClockOffsetMs = observedOffsetMs;
      visualizerClockOffsetSet = true;
    }

    int64_t sourceAgeMs = observedOffsetMs - visualizerClockOffsetMs;
    if (sourceAgeMs < -1000) {
      visualizerClockOffsetMs = static_cast<int64_t>(now) - visualizerPayloadSourceMs;
      sourceAgeMs = 0;
    }
    if (sourceAgeMs > static_cast<int64_t>(VISUALIZER_SOURCE_STALE_MS)) {
      visualizerDiagStaleSourceDrops++;
      visualizerConsecutiveStaleSourceDrops++;

      if (visualizerConsecutiveStaleSourceDrops >= VISUALIZER_SOURCE_RESYNC_DROPS) {
        visualizerClockOffsetMs = observedOffsetMs;
        visualizerClockOffsetSet = true;
        visualizerConsecutiveStaleSourceDrops = 0;
        queueVisualizerLogf("Viz source resync: age=%ldms seq=%ld",
                            static_cast<long>(sourceAgeMs),
                            static_cast<long>(visualizerPayloadHasSeq ? visualizerPayloadSeq : -1));
      } else {
        clearVisualizerLevels(true);
        needsRedraw = false;
        if (sourceAgeMs > 1000 && (now - visualizerLastStaleDropLogMs) > 1000) {
          visualizerLastStaleDropLogMs = now;
          queueVisualizerLogf("Viz drop stale source: age=%ldms seq=%ld",
                              static_cast<long>(sourceAgeMs),
                              static_cast<long>(visualizerPayloadHasSeq ? visualizerPayloadSeq : -1));
        }
        return;
      }
    }
  }

  visualizerConsecutiveStaleSourceDrops = 0;

  const bool audioPresent = visualizerRms > VISUALIZER_NOISE_FLOOR || visualizerPeak > VISUALIZER_NOISE_FLOOR;
  if (audioPresent && !visualizerMutedUntilPlayback) {
    lastActivityMs = visualizerLastPayloadMs;
    playbackActive = true;
    if (activeView == VIEW_VISUALIZER && displayRemoteEnabled && !displaySleeping) {
      visualizerFrameDirty = true;
      visualizerAnimating = true;
      needsRedraw = false;
    }
  } else {
    clearVisualizerLevels(true);
  }
  if (activeView == VIEW_VISUALIZER && !audioPresent) {
    needsRedraw = false;
  }
}

void recordVisualizerDiagnostics(uint32_t now) {
  visualizerDiagPackets++;

  if (visualizerLastArrivalMs != 0) {
    const uint32_t gap = now - visualizerLastArrivalMs;
    if (gap > visualizerDiagMaxGapMs) {
      visualizerDiagMaxGapMs = gap;
    }
    if (gap > VISUALIZER_GAP_WARN_MS) {
      visualizerDiagSlowFrames++;
    }
  }
  visualizerLastArrivalMs = now;

  if (visualizerPayloadHasSeq) {
    if (visualizerLastSeq >= 0) {
      const int32_t diff = visualizerPayloadSeq - visualizerLastSeq;
      if (diff > 1) {
        const uint32_t lost = static_cast<uint32_t>(diff - 1);
        visualizerDiagSeqDrops += lost;
        queueVisualizerLogf("Viz seq jump: last=%ld now=%ld lost=%lu",
                            static_cast<long>(visualizerLastSeq),
                            static_cast<long>(visualizerPayloadSeq),
                            static_cast<unsigned long>(lost));
      } else if (diff <= 0) {
        queueVisualizerLogf("Viz seq reset: last=%ld now=%ld",
                            static_cast<long>(visualizerLastSeq),
                            static_cast<long>(visualizerPayloadSeq));
      }
    }
    visualizerLastSeq = visualizerPayloadSeq;
  }

  if (visualizerLastDiagMs == 0) {
    visualizerLastDiagMs = now;
  } else if ((now - visualizerLastDiagMs) >= VISUALIZER_DIAG_INTERVAL_MS) {
    const uint32_t age = visualizerLastPayloadMs == 0 ? 0 : now - visualizerLastPayloadMs;
    queueVisualizerLogf("Viz diag: pkts=%lu seq=%ld drops=%lu stale=%lu slow=%lu maxgap=%lums age=%lums rssi=%d",
                        static_cast<unsigned long>(visualizerDiagPackets),
                        static_cast<long>(visualizerPayloadHasSeq ? visualizerPayloadSeq : -1),
                        static_cast<unsigned long>(visualizerDiagSeqDrops),
                        static_cast<unsigned long>(visualizerDiagStaleSourceDrops),
                        static_cast<unsigned long>(visualizerDiagSlowFrames),
                        static_cast<unsigned long>(visualizerDiagMaxGapMs),
                        static_cast<unsigned long>(age),
                        WiFi.RSSI());
    visualizerDiagPackets = 0;
    visualizerDiagSeqDrops = 0;
    visualizerDiagSlowFrames = 0;
    visualizerDiagStaleSourceDrops = 0;
    visualizerDiagMaxGapMs = 0;
    visualizerLastDiagMs = now;
  }
}

void publishDisplayState() {
  if (!mqttClient.connected()) {
    return;
  }
  const String stateTopic = String(MQTT_TOPIC_BASE) + "/display/state";
  const char *stateStr = displayRemoteEnabled ? "ON" : "OFF";
  mqttClient.publish(stateTopic.c_str(), stateStr, true);  // retained
  Serial.printf("Published display state: %s\n", stateStr);
}

void publishViewDiscovery() {
  if (!mqttClient.connected()) return;

  const String discoveryTopic = "homeassistant/switch/esp32c3_visualizer_view/config";
  const String commandTopic = String(MQTT_TOPIC_BASE) + "/view/set";
  const String stateTopic = String(MQTT_TOPIC_BASE) + "/view/state";

  String payload = "{";
  payload += "\"name\":\"Visualizer View\",";
  payload += "\"unique_id\":\"esp32c3_visualizer_view\",";
  payload += "\"command_topic\":\"" + commandTopic + "\",";
  payload += "\"state_topic\":\"" + stateTopic + "\",";
  payload += "\"payload_on\":\"VISUALIZER\",";
  payload += "\"payload_off\":\"MEDIA\",";
  payload += "\"state_on\":\"VISUALIZER\",";
  payload += "\"state_off\":\"MEDIA\",";
  payload += "\"icon\":\"mdi:chart-bar\",";
  payload += "\"device\":{";
  payload += "\"identifiers\":[\"esp32c3_cover\"],";
  payload += "\"name\":\"ESP32-C3 Mediadisplay\",";
  payload += "\"manufacturer\":\"Espressif\",";
  payload += "\"model\":\"ESP32-C3 Super Mini\"";
  payload += "}";
  payload += "}";

  mqttClient.publish(discoveryTopic.c_str(), payload.c_str(), true);
  Serial.println("Visualizer view HA discovery published");
}

void publishViewState() {
  if (!mqttClient.connected()) {
    return;
  }
  const String stateTopic = String(MQTT_TOPIC_BASE) + "/view/state";
  const char *stateStr = activeView == VIEW_VISUALIZER ? "VISUALIZER" : "MEDIA";
  mqttClient.publish(stateTopic.c_str(), stateStr, true);
  Serial.printf("Published view state: %s\n", stateStr);
}

void refreshDisplay() {
  if (activeView == VIEW_VISUALIZER) {
    drawVisualizerView(millis());
    return;
  }

  drawMediaView();
}

void drawMediaView() {
  u8g2.clearBuffer();

  const int coverY = (64 - 48) / 2;
  if (coverAvailable) {
    u8g2.drawXBMP(X_OFFSET, coverY, 48, 48, coverBitmap);
  }
  const int textMaxWidth = 128 - TEXT_MARGIN_X - 4 - X_OFFSET;

  // Artist
  u8g2.setFont(u8g2_font_4x6_tf);
  if (currentArtist.length()) {
    const String text = truncateTextToWidth(currentArtist, textMaxWidth);
    u8g2.drawUTF8(TEXT_MARGIN_X + X_OFFSET, ARTIST_Y, text.c_str());
  }

  // Title
  u8g2.setFont(u8g2_font_6x10_tf);
  if (currentTitle.length()) {
    const int titleWidth = u8g2.getUTF8Width(currentTitle.c_str());
    if (titleWidth <= textMaxWidth) {
      u8g2.drawUTF8(TEXT_MARGIN_X + X_OFFSET, TITLE_Y, currentTitle.c_str());
    } else {
      String line1, line2;
      splitTextIntoLines(currentTitle, textMaxWidth, line1, line2);
      u8g2.drawUTF8(TEXT_MARGIN_X + X_OFFSET, TITLE_Y, line1.c_str());
      const int line2Width = u8g2.getUTF8Width(line2.c_str());
      if (line2Width <= textMaxWidth) {
        u8g2.drawUTF8(TEXT_MARGIN_X + X_OFFSET, TITLE_Y2, line2.c_str());
      } else {
        String line2a, line2b;
        splitTextIntoLines(line2, textMaxWidth, line2a, line2b);
        u8g2.drawUTF8(TEXT_MARGIN_X + X_OFFSET, TITLE_Y2, line2a.c_str());
        u8g2.drawUTF8(TEXT_MARGIN_X + X_OFFSET, TITLE_Y3, line2b.c_str());
      }
    }
  }

  // Paused
  if (!playbackActive) {
    u8g2.setFont(u8g2_font_6x10_tf);
    u8g2.drawStr(TEXT_MARGIN_X + X_OFFSET, PAUSED_Y, "Paused");
  }

  // Play symbol
  if (playbackActive) {
    u8g2.setFont(u8g2_font_4x6_tf);
    u8g2.drawTriangle(103 + X_OFFSET, 57, 103 + X_OFFSET, 63, 106 + X_OFFSET, 60);
    u8g2.drawStr(108 + X_OFFSET, 63, "Play");
  }

  u8g2.sendBuffer();
}

void drawVisualizerView(uint32_t now) {
  const bool audioLive = playbackActive && visualizerLastPayloadMs != 0 &&
                         (now - visualizerLastPayloadMs) <= VISUALIZER_STALE_MS &&
                         (visualizerRms > VISUALIZER_NOISE_FLOOR || visualizerPeak > VISUALIZER_NOISE_FLOOR);

  if (!audioLive) {
    blankVisualizerDisplay();
    return;
  }

  u8g2.clearBuffer();
  drawVisualizerTitle();
  drawVisualizerBars(audioLive);
  u8g2.sendBuffer();
  visualizerFrameVisible = true;
  visualizerFrameDirty = false;
  visualizerLastRenderMs = now;
}

void drawVisualizerTitle() {
  if (!currentTitle.length()) {
    return;
  }

  u8g2.setFont(u8g2_font_4x6_tf);
  const String title = truncateTextToWidth(currentTitle, 124);
  const int width = u8g2.getUTF8Width(title.c_str());
  const int x = max(0, (128 - width) / 2);
  u8g2.drawUTF8(x, 7, title.c_str());
}

void drawVisualizerBars(bool audioLive) {
  constexpr uint8_t barWidth = 6;
  constexpr uint8_t barPitch = 8;
  constexpr uint8_t startX = 2;
  constexpr uint8_t centerY = 39;
  constexpr uint8_t maxHalfHeight = 24;
  bool stillAnimating = false;

  for (uint8_t i = 0; i < VISUALIZER_BIN_COUNT; i++) {
    const int16_t target = static_cast<int16_t>(visualizerTargetValue(i, audioLive)) * VISUALIZER_VALUE_SCALE;
    int16_t current = visualizerDisplayBins[i];
    const int16_t diff = target - current;

    if (diff > 0) {
      int16_t step = (diff * VISUALIZER_ATTACK_NUM + 15) / 16;
      if (step < 1) step = 1;
      current += step;
      if (current > target) current = target;
    } else if (diff < 0) {
      int16_t step = ((-diff) * VISUALIZER_RELEASE_NUM + 15) / 16;
      if (step < 1) step = 1;
      current -= step;
      if (current < target) current = target;
    }

    if (abs(target - current) > 1) {
      stillAnimating = true;
    }
    visualizerDisplayBins[i] = current;

    const uint8_t value = constrain((current + (VISUALIZER_VALUE_SCALE / 2)) / VISUALIZER_VALUE_SCALE, 0, VISUALIZER_MAX_VALUE);
    const uint8_t halfHeight = map(value, 0, VISUALIZER_MAX_VALUE, 0, maxHalfHeight);
    if (halfHeight < 2) {
      continue;
    }

    const uint8_t x = startX + i * barPitch;
    const uint8_t top = centerY - halfHeight;
    const uint8_t totalHeight = halfHeight * 2;
    drawVisualizerPill(x, top, barWidth, totalHeight);
  }

  visualizerAnimating = stillAnimating;
}

void drawVisualizerPill(uint8_t x, uint8_t top, uint8_t width, uint8_t height) {
  if (height <= 6) {
    const uint8_t centerY = top + height / 2;
    u8g2.drawDisc(x + 2, centerY, 2);
    u8g2.drawDisc(x + 3, centerY, 2);
    return;
  }

  const uint8_t bottom = top + height - 1;
  u8g2.drawBox(x, top + 2, width, height - 4);
  u8g2.drawDisc(x + 2, top + 2, 2);
  u8g2.drawDisc(x + 3, top + 2, 2);
  u8g2.drawDisc(x + 2, bottom - 2, 2);
  u8g2.drawDisc(x + 3, bottom - 2, 2);
}

uint8_t visualizerTargetValue(uint8_t index, bool audioLive) {
  if (!audioLive) {
    return 0;
  }

  const float bassBoost[VISUALIZER_BIN_COUNT] = {
    1.45f, 1.35f, 1.24f, 1.14f,
    1.05f, 0.99f, 0.94f, 0.90f,
    0.86f, 0.83f, 0.80f, 0.78f,
    0.76f, 0.74f, 0.72f, 0.70f
  };

  int raw = visualizerTargetBins[index] - VISUALIZER_NOISE_FLOOR;
  if (raw < 0) raw = 0;
  if (raw <= 1) {
    return 0;
  }

  const float normalized = raw / static_cast<float>(VISUALIZER_MAX_VALUE - VISUALIZER_NOISE_FLOOR);
  float target = sqrtf(normalized) * VISUALIZER_MAX_VALUE * bassBoost[index];

  if (visualizerRms < 8) {
    target *= 0.45f + visualizerRms * 0.07f;
  }
  if (target > VISUALIZER_MAX_VALUE) {
    target = VISUALIZER_MAX_VALUE;
  }

  return constrain(static_cast<int>(target + 0.5f), 0, VISUALIZER_MAX_VALUE);
}

void clearVisualizerLevels(bool blankDisplay) {
  for (uint8_t i = 0; i < VISUALIZER_BIN_COUNT; i++) {
    visualizerTargetBins[i] = 0;
    visualizerDisplayBins[i] = 0;
  }
  visualizerRms = 0;
  visualizerPeak = 0;
  visualizerLastPayloadMs = 0;
  visualizerFrameDirty = false;
  visualizerAnimating = false;

  if (blankDisplay) {
    blankVisualizerDisplay();
  }
}

void resetVisualizerLiveTiming() {
  visualizerPayloadHasSeq = false;
  visualizerPayloadSeq = -1;
  visualizerPayloadHasTs = false;
  visualizerPayloadSourceMs = 0;
  visualizerClockOffsetSet = false;
  visualizerClockOffsetMs = 0;
  visualizerConsecutiveStaleSourceDrops = 0;
  visualizerLastStaleDropLogMs = 0;
  visualizerDiagPackets = 0;
  visualizerDiagSeqDrops = 0;
  visualizerDiagSlowFrames = 0;
  visualizerDiagStaleSourceDrops = 0;
  visualizerDiagMaxGapMs = 0;
  visualizerLastArrivalMs = 0;
  visualizerLastDiagMs = 0;
  visualizerLastSeq = -1;
  visualizerSubscribeDrainUntilMs = 0;
  pendingVisualizerLogAvailable = false;
}

void blankVisualizerDisplay() {
  if (activeView == VIEW_VISUALIZER && !displaySleeping) {
    u8g2.clearBuffer();
    u8g2.sendBuffer();
  }
  visualizerFrameVisible = false;
  visualizerFrameDirty = false;
  visualizerAnimating = false;
}

void updateDisplayPower(bool wake) {
  if (wake && displaySleeping) {
    u8g2.setPowerSave(0);
    displaySleeping = false;
    needsRedraw = true;
    Serial.println("Display wake");
  } else if (!wake && !displaySleeping) {
    u8g2.setPowerSave(1);
    displaySleeping = true;
    Serial.println("Display sleep");
  }
}

String truncateTextToWidth(const String &value, int maxWidth) {
  if (value.length() == 0 || maxWidth <= 0) return String();
  if (u8g2.getUTF8Width(value.c_str()) <= maxWidth) return value;
  for (int end = value.length(); end > 0; end--) {
    if (u8g2.getUTF8Width(value.substring(0, end).c_str()) <= maxWidth)
      return value.substring(0, end);
  }
  return String();
}

bool isVowel(char c) {
  c = tolower(c);
  return strchr("aeiouäöü", c) != nullptr;
}

void splitTextIntoLines(const String &text, int maxWidth, String &line1, String &line2) {
  line1 = line2 = "";
  int lastSpace = -1;
  String current = "";

  for (int i = 0; i < text.length(); i++) {
    current += text.charAt(i);
    if (text.charAt(i) == ' ') lastSpace = i;

    if (u8g2.getUTF8Width(current.c_str()) > maxWidth) {
      if (lastSpace > 0) {
        line1 = text.substring(0, lastSpace);
        line2 = text.substring(lastSpace + 1);
      } else {
        for (int j = i - 1; j > 0; j--) {
          if (isVowel(text.charAt(j))) {
            line1 = text.substring(0, j + 1) + "-";
            line2 = text.substring(j + 1);
            break;
          }
        }
        if (line1.length() == 0) {
          line1 = text.substring(0, i);
          line2 = text.substring(i);
        }
      }
      break;
    }
  }

  if (line1.length() == 0) {
    line1 = text;
    line2 = "";
  }
  line1 = truncateTextToWidth(line1, maxWidth);
}

bool parseVisualizerPayload(const uint8_t *payload, size_t length) {
  if (length < 8 || length >= VISUALIZER_JSON_BUFFER_SIZE) {
    return false;
  }

  memcpy(visualizerJsonBuffer, payload, length);
  visualizerJsonBuffer[length] = '\0';
  const char *json = visualizerJsonBuffer;

  visualizerPayloadHasSeq = false;
  visualizerPayloadSeq = -1;
  visualizerPayloadHasTs = false;
  visualizerPayloadSourceMs = 0;
  uint8_t parsedBins[VISUALIZER_BIN_COUNT] = {0};
  const char *binsKey = strstr(json, "\"bins\"");
  if (binsKey == nullptr) {
    return false;
  }
  const char *pos = strchr(binsKey, '[');
  if (pos == nullptr) {
    return false;
  }
  pos++;

  uint8_t parsedCount = 0;
  while (parsedCount < VISUALIZER_BIN_COUNT && *pos != '\0') {
    while (*pos != '\0') {
      const char c = *pos;
      if ((c >= '0' && c <= '9') || c == '-') {
        break;
      }
      if (c == ']') {
        return false;
      }
      pos++;
    }

    char *end = nullptr;
    const long number = strtol(pos, &end, 10);
    if (end == pos) {
      return false;
    }
    pos = end;
    parsedBins[parsedCount] = constrain(number, 0, VISUALIZER_MAX_VALUE);
    parsedCount++;
  }

  if (parsedCount != VISUALIZER_BIN_COUNT) {
    return false;
  }

  for (uint8_t i = 0; i < VISUALIZER_BIN_COUNT; i++) {
    visualizerTargetBins[i] = parsedBins[i];
  }

  int value = 0;
  if (parseJsonIntField(json, "rms", value)) {
    visualizerRms = constrain(value, 0, VISUALIZER_MAX_VALUE);
  }

  if (parseJsonIntField(json, "peak", value)) {
    visualizerPeak = constrain(value, 0, VISUALIZER_MAX_VALUE);
  } else {
    uint8_t maxBin = 0;
    for (uint8_t i = 0; i < VISUALIZER_BIN_COUNT; i++) {
      if (visualizerTargetBins[i] > maxBin) {
        maxBin = visualizerTargetBins[i];
      }
    }
    visualizerPeak = maxBin;
  }

  if (parseJsonIntField(json, "seq", value)) {
    visualizerPayloadSeq = value;
    visualizerPayloadHasSeq = true;
  }

  int64_t timestampMs = 0;
  if (parseJsonTimestampMillisField(json, "ts", timestampMs)) {
    visualizerPayloadSourceMs = timestampMs;
    visualizerPayloadHasTs = true;
  }

  return true;
}

const char *findJsonField(const char *json, const char *field) {
  char key[24];
  snprintf(key, sizeof(key), "\"%s\"", field);
  return strstr(json, key);
}

void queueVisualizerLogf(const char *format, ...) {
  va_list args;
  va_start(args, format);
  vsnprintf(pendingVisualizerLog, sizeof(pendingVisualizerLog), format, args);
  va_end(args);

  pendingVisualizerLogAvailable = true;
}

bool topicEndsWith(const char *topic, const char *suffix) {
  const size_t topicLength = strlen(topic);
  const size_t suffixLength = strlen(suffix);
  if (suffixLength > topicLength) {
    return false;
  }
  return strcmp(topic + topicLength - suffixLength, suffix) == 0;
}

bool parseJsonIntField(const char *json, const char *field, int &value) {
  const char *keyPos = findJsonField(json, field);
  if (keyPos == nullptr) {
    return false;
  }

  const char *pos = strchr(keyPos, ':');
  if (pos == nullptr) {
    return false;
  }
  pos++;
  while (*pos == ' ' || *pos == '\t' || *pos == '"') {
    pos++;
  }

  char *end = nullptr;
  const long parsed = strtol(pos, &end, 10);
  if (end == pos) {
    return false;
  }

  value = static_cast<int>(parsed);
  return true;
}

bool parseJsonTimestampMillisField(const char *json, const char *field, int64_t &value) {
  const char *keyPos = findJsonField(json, field);
  if (keyPos == nullptr) {
    return false;
  }

  const char *pos = strchr(keyPos, ':');
  if (pos == nullptr) {
    return false;
  }
  pos++;
  while (*pos == ' ' || *pos == '\t' || *pos == '"') {
    pos++;
  }

  int64_t seconds = 0;
  bool hasDigit = false;
  while (*pos != '\0') {
    const char c = *pos;
    if (c < '0' || c > '9') {
      break;
    }
    hasDigit = true;
    seconds = seconds * 10 + (c - '0');
    pos++;
  }

  if (!hasDigit) {
    return false;
  }

  int16_t millisPart = 0;
  int8_t digits = 0;
  if (*pos == '.') {
    pos++;
    while (*pos != '\0' && digits < 3) {
      const char c = *pos;
      if (c < '0' || c > '9') {
        break;
      }
      millisPart = millisPart * 10 + (c - '0');
      digits++;
      pos++;
    }
    while (digits < 3) {
      millisPart *= 10;
      digits++;
    }
  }

  value = seconds * 1000 + millisPart;
  return true;
}
