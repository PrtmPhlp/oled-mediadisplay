#include <Arduino.h>
#include <WiFi.h>
#include <WebServer.h>
#include <ElegantOTA.h>
#include <PubSubClient.h>
#include <Preferences.h>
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

constexpr const char *FIRMWARE_TAG = "oled-art-20261223a";
constexpr uint32_t DISPLAY_TIMEOUT_MS = 2UL * 60UL * 1000UL;  // display off this long after playback stopped
constexpr uint32_t RETAINED_WINDOW_MS = 3000;  // messages right after subscribing are treated as retained
constexpr uint32_t INTRO_MS = 8000;            // title screen shown on track change (AUTO)
constexpr uint32_t INFO_INTERVAL_MS = 60000;
constexpr uint32_t AUDIO_SILENCE_MS = 2000;       // this long without audio in the stream = paused
constexpr uint32_t AUDIO_STREAM_LOST_MS = 5000;   // no frames at all: fall back to Shairport's state
constexpr uint8_t CONTRAST_PLAYING = 255;
constexpr uint8_t CONTRAST_PAUSED = 30;
constexpr uint32_t VISUALIZER_STALE_MS = 250;
constexpr uint32_t VISUALIZER_RENDER_INTERVAL_MS = 33;
constexpr uint32_t VISUALIZER_DIAG_INTERVAL_MS = 5000;
constexpr uint32_t VISUALIZER_GAP_WARN_MS = 150;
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
static bool shairportPlaying = false;       // Shairport's own state; lags by up to a minute on pause
static uint32_t audioFrameMs = 0;           // last visualizer frame of any kind
static uint32_t audioHeardMs = 0;           // last visualizer frame that carried audio
static bool audioFrameSeen = false;
static bool audioHeard = false;
static uint32_t mqttConnectedAtMs = 0;
static uint32_t lastInfoPublishMs = 0;

// Track progress (from Shairport ssnc/prgr + core/astm)
static bool progressValid = false;
static uint32_t trackDurationMs = 0;     // core/astm of the current track
static uint32_t progressDurationMs = 0;  // duration the progress values refer to
static uint32_t progressPosMs = 0;       // position at progressAnchorMs
static uint32_t progressAnchorMs = 0;

// Progress bar of the title view, selectable via MQTT / Home Assistant.
// The values are stored in NVS, so keep them stable.
constexpr uint8_t PROGRESS_STYLE_LINE = 3;  // dotted track, solid elapsed part
constexpr uint8_t PROGRESS_STYLE_TIME = 6;  // elapsed and total time with a line in between
static uint8_t progressStyle = PROGRESS_STYLE_LINE;

// Mode "Kunst". Declared up here because the Arduino builder puts its generated
// prototypes ahead of the first function.
struct ArtStar {
  int32_t x, y;   // position in space; on screen: centre + x * 256 / z
  int16_t z;      // depth, 8.8
  uint8_t band;   // spectrum band this star listens to
  uint8_t flare;  // frames it still lights up
};

struct ArtInput {
  bool fields = false;  // the last frame carried the beat fields
  uint32_t fieldsMs = 0;
  int beatCount = 0;
  int kickCount = 0;
  int impactCount = 0;
  int hat = 0;
  int energy = 0;
  int drive = 0;
  int note = 0;    // snares, claps, new notes
  int vocal = 0;
  int build = 0;   // build-up before a drop
  int bass = 0;
  int treble = 0;
  // Events waiting for the next drawn frame.
  int kickPulse = 0;  // strength 0..63
  bool beatPulse = false;
  bool snarePulse = false;
  bool impactPulse = false;
};

constexpr uint8_t ART_JUMP_FRAMES = 24;
static uint8_t artJump = 0;  // frames left of the hyperspace jump after a track change
static bool artTrackChanged = false;  // for the other dot scenes

// Track change intro
static bool introActive = false;
static uint32_t introStartMs = 0;

// MQTT toggle
static bool displayRemoteEnabled = true;

enum DisplayView : uint8_t {
  VIEW_MEDIA,       // cover + title + progress
  VIEW_VISUALIZER,  // full-screen spectrum
  VIEW_AUTO,        // MEDIA for a few seconds on track change, then VISUALIZER
  VIEW_METER = 4,   // peak meter needle + title (3 was a removed mode; values are stored in NVS)
  VIEW_ART = 5,     // flight through stars that react to the music
  // 6 was a removed mode
  VIEW_SWARM = 7,   // swarms of dots circling wandering centres
  VIEW_RIBBON = 8,  // dotted ribbons flowing along changing curves
  VIEW_ORB = 9      // a turning ball of dots with a ring
};

static DisplayView activeView = VIEW_MEDIA;  // selected mode; screenView() is what is drawn
static Preferences prefs;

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
static uint32_t visualizerLastRenderMs = 0;
static bool visualizerPayloadHasSeq = false;
static int32_t visualizerPayloadSeq = -1;
static uint32_t visualizerDiagPackets = 0;
static uint32_t visualizerDiagSeqDrops = 0;
static uint32_t visualizerDiagSlowFrames = 0;
static uint32_t visualizerDiagMaxGapMs = 0;
static uint32_t visualizerLastArrivalMs = 0;
static uint32_t visualizerLastDiagMs = 0;
static int32_t visualizerLastSeq = -1;
static int32_t visualizerSeqStep = 0;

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
DisplayView screenView();
bool screenUsesVisualizer();
bool inRetainedWindow();
const char *viewName(DisplayView view);
void setPlaying(bool playing, uint32_t at);
void updatePlaybackState(uint32_t now);
void onTrackChanged();
void handlePlayingPayload(const uint8_t *payload, size_t length);
void handleProgressPayload(const uint8_t *payload, size_t length);
void handleDurationPayload(const uint8_t *payload, size_t length);
uint32_t progressPositionMs(uint32_t now);
void publishInfo();
void updateContrast();
void drawAnimatedScreen(uint32_t now);
bool drawMeterView(uint32_t now, bool audioLive);
bool updateVisualizerLevels(bool audioLive);
uint8_t visualizerLevel(uint8_t index);
void drawProgressLine(uint32_t now);
void handleProgressStylePayload(const uint8_t *payload, size_t length);
void publishProgressStyle();
void artReadBeatFields(const char *json, uint32_t now);
void drawArtView(uint32_t now, bool audioLive);
void drawSwarmView(uint32_t now, bool audioLive);
void drawRibbonView(uint32_t now, bool audioLive);
void drawOrbView(uint32_t now, bool audioLive);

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
  Serial.printf("Firmware: %s\n", FIRMWARE_TAG);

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
  u8g2.setContrast(CONTRAST_PAUSED);

  prefs.begin("oled", false);
  const uint8_t storedView = prefs.getUChar("view", VIEW_MEDIA);
  progressStyle = prefs.getUChar("pstyle", PROGRESS_STYLE_LINE);
  if (progressStyle != PROGRESS_STYLE_TIME) {
    progressStyle = PROGRESS_STYLE_LINE;
  }
  if (storedView == VIEW_VISUALIZER || storedView == VIEW_AUTO || storedView == VIEW_METER || storedView == VIEW_ART ||
      storedView == VIEW_SWARM || storedView == VIEW_RIBBON || storedView == VIEW_ORB) {
    activeView = static_cast<DisplayView>(storedView);
  }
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
    } else if (topicEndsWith(topic, "/playing")) {
      handlePlayingPayload(payload, length);
    } else if (topicEndsWith(topic, "/play_start") || topicEndsWith(topic, "/play_resume")) {
      // Event topics are retained by the broker; only trust them when they arrive live.
      if (!inRetainedWindow()) shairportPlaying = true;
    } else if (topicEndsWith(topic, "/play_end")) {
      if (!inRetainedWindow()) shairportPlaying = false;
    } else if (topicEndsWith(topic, "/ssnc/prgr")) {
      handleProgressPayload(payload, length);
    } else if (topicEndsWith(topic, "/core/astm")) {
      handleDurationPayload(payload, length);
    } else if (topicEndsWith(topic, "/progress_style/set")) {
      handleProgressStylePayload(payload, length);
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
  updatePlaybackState(now);
  // Stay awake for as long as something is playing; sleep a while after it stopped.
  const bool timedOut = !playbackActive && (now - lastActivityMs) > DISPLAY_TIMEOUT_MS;
  const bool shouldBeAwake = displayRemoteEnabled && !timedOut;
  updateDisplayPower(shouldBeAwake);
  updateContrast();
  syncVisualizerSubscription();

  if (mqttClient.connected() && (now - lastInfoPublishMs) >= INFO_INTERVAL_MS) {
    publishInfo();
  }

  static DisplayView lastScreen = VIEW_MEDIA;
  const DisplayView screen = screenView();
  if (screen != lastScreen) {
    lastScreen = screen;
    needsRedraw = true;
  }
  const bool animated = screen != VIEW_MEDIA;

  // Advance the progress display once per second.
  static uint32_t lastProgressTickMs = 0;
  if (playbackActive && progressValid && (now - lastProgressTickMs) >= 1000) {
    lastProgressTickMs = now;
    if (screen == VIEW_MEDIA) {
      needsRedraw = true;
    }
  }

  if (animated && visualizerFrameVisible && visualizerLastPayloadMs != 0 &&
      (now - visualizerLastPayloadMs) > VISUALIZER_STALE_MS) {
    clearVisualizerLevels(false);
    visualizerFrameDirty = true;
    logLine("Visualizer blank: stale");
  }

  if (animated && displayRemoteEnabled && !displaySleeping &&
      (visualizerFrameDirty || visualizerAnimating || screen >= VIEW_ART) &&
      (now - visualizerLastRenderMs) >= VISUALIZER_RENDER_INTERVAL_MS) {
    drawAnimatedScreen(now);
    needsRedraw = false;
  }

  if (shouldBeAwake && needsRedraw) {
    refreshDisplay();
    needsRedraw = false;
  }

  delay(1);
}

DisplayView screenView() {
  if (activeView == VIEW_AUTO) {
    if (introActive && (millis() - introStartMs) < INTRO_MS) {
      return VIEW_MEDIA;
    }
    return playbackActive ? VIEW_VISUALIZER : VIEW_MEDIA;
  }
  return activeView;
}

bool screenUsesVisualizer() {
  return screenView() != VIEW_MEDIA;
}

bool inRetainedWindow() {
  return (millis() - mqttConnectedAtMs) < RETAINED_WINDOW_MS;
}

const char *viewName(DisplayView view) {
  switch (view) {
    case VIEW_VISUALIZER: return "VISUALIZER";
    case VIEW_AUTO: return "AUTO";
    case VIEW_METER: return "METER";
    case VIEW_ART: return "ART";
    case VIEW_SWARM: return "SWARM";
    case VIEW_RIBBON: return "RIBBONS";
    case VIEW_ORB: return "ORB";
    default: return "MEDIA";
  }
}

void updateContrast() {
  static uint8_t appliedContrast = 0;
  const uint8_t wanted = playbackActive ? CONTRAST_PLAYING : CONTRAST_PAUSED;
  if (wanted != appliedContrast) {
    u8g2.setContrast(wanted);
    appliedContrast = wanted;
  }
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
  const String base = MQTT_TOPIC_BASE;
  const String statusTopic = base + "/status";
  if (mqttClient.connect("esp32c3-cover", MQTT_USER, MQTT_PASS, statusTopic.c_str(), 0, true, "offline")) {
    mqttConnectedAtMs = millis();
    mqttClient.publish(statusTopic.c_str(), "online", true);
    logf("MQTT connected, remote logs on %s/debug/log", MQTT_TOPIC_BASE);
    mqttClient.subscribe((base + "/cover_mono").c_str());
    mqttClient.subscribe((base + "/title").c_str());
    mqttClient.subscribe((base + "/artist").c_str());
    mqttClient.subscribe((base + "/playing").c_str());
    mqttClient.subscribe((base + "/play_start").c_str());
    mqttClient.subscribe((base + "/play_end").c_str());
    mqttClient.subscribe((base + "/play_resume").c_str());
    mqttClient.subscribe((base + "/ssnc/prgr").c_str());
    mqttClient.subscribe((base + "/core/astm").c_str());
    mqttClient.subscribe((base + "/progress_style/set").c_str());
    mqttClient.subscribe((base + "/display/set").c_str());
    mqttClient.subscribe((base + "/view/set").c_str());
    mqttClient.subscribe("iotstack/shairport/view/set");
    visualizerSubscribed = false;
    syncVisualizerSubscription();
    publishDisplayState();
    publishViewDiscovery();
    publishViewState();
    publishProgressStyle();
    publishInfo();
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

  const bool shouldSubscribe = displayRemoteEnabled;  // also needed for play/pause detection
  if (shouldSubscribe && !visualizerSubscribed) {
    resetVisualizerLiveTiming();
    clearVisualizerLevels(false);
    visualizerFrameDirty = true;
    mqttClient.subscribe(VISUALIZER_TOPIC);
    visualizerSubscribed = true;
    logLine("Visualizer MQTT subscribed");
  } else if (!shouldSubscribe && visualizerSubscribed) {
    mqttClient.unsubscribe(VISUALIZER_TOPIC);
    visualizerSubscribed = false;
    clearVisualizerLevels(screenUsesVisualizer());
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
    // Shairport clears the cover on every track change before sending the new one.
    if (coverAvailable) {
      coverAvailable = false;
      needsRedraw = true;
    }
    return;
  }
  if (length != COVER_BITMAP_BYTES) {
    Serial.printf("Cover mono wrong size: %u bytes\n", static_cast<unsigned>(length));
    return;
  }

  memcpy(coverBitmap, payload, COVER_BITMAP_BYTES);
  coverAvailable = true;
  needsRedraw = true;
  Serial.printf("Cover mono received (%u bytes)\n", COVER_BITMAP_BYTES);
}

void handleArtistPayload(const uint8_t *payload, size_t length) {
  String newArtist((const char *)payload, length);
  newArtist.trim();
  if (newArtist != currentArtist) {
    currentArtist = newArtist;
    onTrackChanged();
    Serial.printf("Artist: %s\n", currentArtist.c_str());
  }
}

void handleTitlePayload(const uint8_t *payload, size_t length) {
  String newTitle((const char *)payload, length);
  newTitle.trim();
  if (newTitle != currentTitle) {
    currentTitle = newTitle;
    onTrackChanged();
    Serial.printf("Title: %s\n", currentTitle.c_str());
  }
}

// Shairport repeats the metadata bundle mid-track with identical strings, so
// this only runs when title or artist really changed.
void onTrackChanged() {
  const uint32_t now = millis();
  progressValid = false;
  introActive = true;
  introStartMs = now;
  artJump = ART_JUMP_FRAMES;
  artTrackChanged = true;
  if (!inRetainedWindow()) {
    lastActivityMs = now;
  }
  needsRedraw = true;
  if (screenUsesVisualizer()) {
    visualizerFrameDirty = true;
  }
}

void handlePlayingPayload(const uint8_t *payload, size_t length) {
  if (length == 0) {
    return;
  }
  shairportPlaying = payload[0] == '1';
}

// Play/pause follows the audio itself: the visualizer stream goes silent the
// moment playback stops, while Shairport reports a pause much later. Shairport's
// state is only used when the stream is not available at all.
void updatePlaybackState(uint32_t now) {
  const bool streamAlive = audioFrameSeen && (now - audioFrameMs) < AUDIO_STREAM_LOST_MS;
  if (!streamAlive) {
    setPlaying(shairportPlaying, now);
    return;
  }

  const bool playing = audioHeard && (now - audioHeardMs) < AUDIO_SILENCE_MS;
  // When audio stops, the track position froze when the audio was last heard.
  setPlaying(playing, playing ? now : audioHeardMs);
}

void setPlaying(bool playing, uint32_t at) {
  if (playing == playbackActive) {
    return;
  }

  const uint32_t now = millis();
  if (!playing) {
    if (static_cast<int32_t>(at - progressAnchorMs) < 0) {
      at = progressAnchorMs;
    }
    progressPosMs = progressPositionMs(at);  // freeze at the position where playback stopped
  }
  progressAnchorMs = now;
  playbackActive = playing;
  lastActivityMs = now;
  needsRedraw = true;
  if (!playing) {
    clearVisualizerLevels(false);
    visualizerFrameDirty = true;
  }
  Serial.println(playing ? "Playback started" : "Playback ended");
}

void handleDurationPayload(const uint8_t *payload, size_t length) {
  if (length != 4) {
    return;
  }
  trackDurationMs = (static_cast<uint32_t>(payload[0]) << 24) | (static_cast<uint32_t>(payload[1]) << 16) |
                    (static_cast<uint32_t>(payload[2]) << 8) | payload[3];
}

// "start/current/end" in RTP frames. The retained copy carries no time
// reference, so only a live message may start the progress display.
void handleProgressPayload(const uint8_t *payload, size_t length) {
  if (inRetainedWindow() || length == 0 || length >= 48) {
    return;
  }

  char text[48];
  memcpy(text, payload, length);
  text[length] = '\0';

  char *end = nullptr;
  const uint32_t startFrame = strtoul(text, &end, 10);
  if (*end != '/') return;
  const uint32_t currentFrame = strtoul(end + 1, &end, 10);
  if (*end != '/') return;
  const uint32_t endFrame = strtoul(end + 1, &end, 10);

  const uint32_t totalFrames = endFrame - startFrame;  // unsigned: survives RTP wrap-around
  if (totalFrames == 0) {
    progressValid = false;
    return;
  }
  uint32_t elapsedFrames = currentFrame - startFrame;
  if (elapsedFrames > totalFrames) {
    elapsedFrames = static_cast<int32_t>(elapsedFrames) < 0 ? 0 : totalFrames;
  }

  // Prefer the track duration from core/astm; it makes the sample rate irrelevant.
  uint32_t durationMs = trackDurationMs;
  const uint32_t framesPerMs = durationMs ? totalFrames / durationMs : 0;
  if (framesPerMs < 8 || framesPerMs > 400) {
    durationMs = static_cast<uint32_t>(static_cast<uint64_t>(totalFrames) * 10 / 441);
  }
  if (durationMs == 0) {
    progressValid = false;
    return;
  }

  progressDurationMs = durationMs;
  progressPosMs = static_cast<uint32_t>(static_cast<uint64_t>(elapsedFrames) * durationMs / totalFrames);
  progressAnchorMs = millis();
  progressValid = true;
  needsRedraw = true;
}

uint32_t progressPositionMs(uint32_t now) {
  if (!progressValid) {
    return 0;
  }
  uint32_t position = progressPosMs;
  if (playbackActive) {
    position += now - progressAnchorMs;
  }
  return position > progressDurationMs ? progressDurationMs : position;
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
  if (cmd == "ON" || cmd == "1" || cmd == "TRUE" || cmd == "VISUALIZER" || cmd == "VIZ" || cmd == "EQ" || cmd == "SPEKTRUM") {
    newView = VIEW_VISUALIZER;
  } else if (cmd == "OFF" || cmd == "0" || cmd == "FALSE" || cmd == "MEDIA" || cmd == "COVER" || cmd == "NOWPLAYING" || cmd == "TITEL") {
    newView = VIEW_MEDIA;
  } else if (cmd == "AUTO" || cmd == "AUTOMATIK") {
    newView = VIEW_AUTO;
  } else if (cmd == "METER" || cmd == "VU") {
    newView = VIEW_METER;
  } else if (cmd == "ART" || cmd == "KUNST") {
    newView = VIEW_ART;
  } else if (cmd == "SWARM" || cmd == "SCHWARM") {
    newView = VIEW_SWARM;
  } else if (cmd == "RIBBONS" || cmd == "BäNDER" || cmd == "BAENDER") {  // toUpperCase leaves "ä" alone
    newView = VIEW_RIBBON;
  } else if (cmd == "ORB" || cmd == "KUGEL") {
    newView = VIEW_ORB;
  }

  if (newView != activeView) {
    activeView = newView;
    prefs.putUChar("view", activeView);
    introActive = false;
    lastActivityMs = millis();
    needsRedraw = true;
    Serial.printf("MQTT View: %s\n", viewName(activeView));
    syncVisualizerSubscription();
  }

  publishViewState();
}

void handleVisualizerPayload(const uint8_t *payload, size_t length) {
  if (!displayRemoteEnabled) {
    return;
  }

  if (!parseVisualizerPayload(payload, length)) {
    Serial.println("Visualizer payload parse failed");
    return;
  }

  // The stream also tells every view, and the sleeping display, whether music is playing.
  const uint32_t now = millis();
  const bool audioPresent = visualizerRms > VISUALIZER_NOISE_FLOOR || visualizerPeak > VISUALIZER_NOISE_FLOOR;
  audioFrameMs = now;
  audioFrameSeen = true;
  if (audioPresent) {
    audioHeardMs = now;
    audioHeard = true;
  }

  if (activeView == VIEW_MEDIA || displaySleeping) {
    return;
  }

  visualizerLastPayloadMs = now;
  recordVisualizerDiagnostics(now);

  if (audioPresent && playbackActive) {
    if (screenUsesVisualizer()) {
      visualizerFrameDirty = true;
      visualizerAnimating = true;
    }
  } else {
    clearVisualizerLevels(false);
    if (screenUsesVisualizer()) {
      visualizerFrameDirty = true;
    }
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
      if (diff <= 0) {
        queueVisualizerLogf("Viz seq reset: last=%ld now=%ld",
                            static_cast<long>(visualizerLastSeq),
                            static_cast<long>(visualizerPayloadSeq));
        visualizerSeqStep = 0;
      } else if (visualizerSeqStep == 0 || diff < visualizerSeqStep) {
        // The publisher numbers analysis frames, not MQTT frames, so the
        // normal step can be larger than 1. Learn it instead of assuming 1.
        visualizerSeqStep = diff;
      } else if (diff > visualizerSeqStep) {
        visualizerDiagSeqDrops += static_cast<uint32_t>(diff / visualizerSeqStep - 1);
      }
    }
    visualizerLastSeq = visualizerPayloadSeq;
  }

  if (visualizerLastDiagMs == 0) {
    visualizerLastDiagMs = now;
  } else if ((now - visualizerLastDiagMs) >= VISUALIZER_DIAG_INTERVAL_MS) {
    const uint32_t age = visualizerLastPayloadMs == 0 ? 0 : now - visualizerLastPayloadMs;
    queueVisualizerLogf("Viz diag: pkts=%lu seq=%ld drops=%lu slow=%lu maxgap=%lums age=%lums rssi=%d",
                        static_cast<unsigned long>(visualizerDiagPackets),
                        static_cast<long>(visualizerPayloadHasSeq ? visualizerPayloadSeq : -1),
                        static_cast<unsigned long>(visualizerDiagSeqDrops),
                        static_cast<unsigned long>(visualizerDiagSlowFrames),
                        static_cast<unsigned long>(visualizerDiagMaxGapMs),
                        static_cast<unsigned long>(age),
                        WiFi.RSSI());
    visualizerDiagPackets = 0;
    visualizerDiagSeqDrops = 0;
    visualizerDiagSlowFrames = 0;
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

  const String commandTopic = String(MQTT_TOPIC_BASE) + "/view/set";
  const String stateTopic = String(MQTT_TOPIC_BASE) + "/view/state";
  const String statusTopic = String(MQTT_TOPIC_BASE) + "/status";

  String common = "\"command_topic\":\"" + commandTopic + "\",";
  common += "\"state_topic\":\"" + stateTopic + "\",";
  common += "\"availability_topic\":\"" + statusTopic + "\",";
  common += "\"device\":{";
  common += "\"identifiers\":[\"esp32c3_cover\"],";
  common += "\"name\":\"ESP32-C3 Mediadisplay\",";
  common += "\"manufacturer\":\"Espressif\",";
  common += "\"model\":\"ESP32-C3 Super Mini\",";
  common += "\"sw_version\":\"" + String(FIRMWARE_TAG) + "\"";
  common += "}";

  // Existing switch stays valid: on = spectrum is (part of) the selected mode.
  String payload = "{";
  payload += "\"name\":\"Visualizer View\",";
  payload += "\"unique_id\":\"esp32c3_visualizer_view\",";
  payload += "\"payload_on\":\"VISUALIZER\",";
  payload += "\"payload_off\":\"MEDIA\",";
  payload += "\"state_on\":\"VISUALIZER\",";
  payload += "\"state_off\":\"MEDIA\",";
  payload += "\"value_template\":\"{{ 'VISUALIZER' if value in ['VISUALIZER','AUTO'] else 'MEDIA' }}\",";
  payload += "\"icon\":\"mdi:chart-bar\",";
  payload += common;
  payload += "}";
  mqttClient.publish("homeassistant/switch/esp32c3_visualizer_view/config", payload.c_str(), true);

  payload = "{";
  payload += "\"name\":\"OLED Ansicht\",";
  payload += "\"unique_id\":\"esp32c3_oled_view\",";
  payload += "\"options\":[\"Titel\",\"Spektrum\",\"Automatik\",\"Meter\",\"Kunst\",\"Schwarm\",\"Bänder\",\"Kugel\"],";
  payload += "\"value_template\":\"{{ {'MEDIA':'Titel','VISUALIZER':'Spektrum','AUTO':'Automatik','METER':'Meter','ART':'Kunst','SWARM':'Schwarm','RIBBONS':'Bänder','ORB':'Kugel'}.get(value, 'Titel') }}\",";
  payload += "\"icon\":\"mdi:monitor\",";
  payload += common;
  payload += "}";
  mqttClient.publish("homeassistant/select/esp32c3_oled_view/config", payload.c_str(), true);

  payload = "{";
  payload += "\"name\":\"OLED Fortschritt\",";
  payload += "\"unique_id\":\"esp32c3_oled_progress_style\",";
  payload += "\"options\":[\"Linie\",\"Zeit\"],";
  payload += "\"command_topic\":\"" + String(MQTT_TOPIC_BASE) + "/progress_style/set\",";
  payload += "\"state_topic\":\"" + String(MQTT_TOPIC_BASE) + "/progress_style/state\",";
  payload += "\"availability_topic\":\"" + statusTopic + "\",";
  payload += "\"icon\":\"mdi:progress-helper\",";
  payload += "\"device\":{\"identifiers\":[\"esp32c3_cover\"]}";
  payload += "}";
  mqttClient.publish("homeassistant/select/esp32c3_oled_progress_style/config", payload.c_str(), true);

  // The scene select of the particle study is gone: remove it from Home Assistant.
  mqttClient.publish("homeassistant/select/esp32c3_oled_art_style/config", "", true);
  mqttClient.publish((String(MQTT_TOPIC_BASE) + "/art_style/state").c_str(), "", true);

  Serial.println("View HA discovery published");
}

void publishViewState() {
  if (!mqttClient.connected()) {
    return;
  }
  const String stateTopic = String(MQTT_TOPIC_BASE) + "/view/state";
  mqttClient.publish(stateTopic.c_str(), viewName(activeView), true);
  Serial.printf("Published view state: %s\n", viewName(activeView));
}

void publishInfo() {
  lastInfoPublishMs = millis();
  if (!mqttClient.connected()) {
    return;
  }

  char payload[192];
  snprintf(payload, sizeof(payload),
           "{\"fw\":\"%s\",\"ip\":\"%s\",\"rssi\":%d,\"uptime_s\":%lu,\"view\":\"%s\"}",
           FIRMWARE_TAG, WiFi.localIP().toString().c_str(), WiFi.RSSI(),
           static_cast<unsigned long>(millis() / 1000UL), viewName(activeView));
  const String topic = String(MQTT_TOPIC_BASE) + "/info";
  mqttClient.publish(topic.c_str(), payload, true);
}

void refreshDisplay() {
  if (screenUsesVisualizer()) {
    drawAnimatedScreen(millis());
    return;
  }

  drawMediaView();
}

// The panel shows buffer columns 0 and 1 wrapped around at its right edge,
// so nothing may be drawn left of X_OFFSET.
constexpr uint8_t X_OFFSET = 2;
constexpr uint8_t TEXT_MARGIN_X = 48 + 4;
constexpr uint8_t ARTIST_Y = 14;
constexpr uint8_t TITLE_Y = 26;
constexpr uint8_t TITLE_Y2 = 36;  // Second Title-Row
constexpr uint8_t TITLE_Y3 = 46;  // Third Title-Row
constexpr uint8_t PROGRESS_WIDTH = 114;  // ends left of the play/pause icon
constexpr uint8_t STATE_ICON_X = 121;    // 6x7 px icon in the bottom right corner
constexpr uint8_t STATE_ICON_Y = 57;

// Mode "Titel": cover, artist, title and a thin track progress line.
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

  // Play / pause icon, bottom right
  if (playbackActive) {
    u8g2.drawTriangle(STATE_ICON_X + 1, STATE_ICON_Y, STATE_ICON_X + 1, STATE_ICON_Y + 6, STATE_ICON_X + 5,
                      STATE_ICON_Y + 3);
  } else {
    u8g2.drawBox(STATE_ICON_X, STATE_ICON_Y, 2, 7);
    u8g2.drawBox(STATE_ICON_X + 4, STATE_ICON_Y, 2, 7);
  }

  drawProgressLine(millis());

  u8g2.sendBuffer();
}

// Track progress along the bottom edge; nothing is drawn until a live
// position is known.
void drawProgressLine(uint32_t now) {
  if (!progressValid || progressDurationMs == 0) {
    return;
  }

  const uint32_t position = progressPositionMs(now);
  const uint32_t duration = progressDurationMs;
  auto scaled = [position, duration](int width) {
    return static_cast<int>(static_cast<uint64_t>(position) * width / duration);
  };
  const int x0 = X_OFFSET;

  if (progressStyle == PROGRESS_STYLE_LINE) {
    for (int x = 0; x < PROGRESS_WIDTH; x += 3) {
      u8g2.drawPixel(x0 + x, 60);
    }
    const int elapsed = scaled(PROGRESS_WIDTH);
    if (elapsed > 0) u8g2.drawBox(x0, 59, elapsed, 3);
    return;
  }

  char elapsedText[12];
  char totalText[12];
  const unsigned long elapsedSeconds = position / 1000UL;
  const unsigned long totalSeconds = duration / 1000UL;
  snprintf(elapsedText, sizeof(elapsedText), "%lu:%02lu", elapsedSeconds / 60UL, elapsedSeconds % 60UL);
  snprintf(totalText, sizeof(totalText), "%lu:%02lu", totalSeconds / 60UL, totalSeconds % 60UL);
  u8g2.setFont(u8g2_font_4x6_tf);
  const int totalWidth = u8g2.getStrWidth(totalText);
  const int lineX = x0 + u8g2.getStrWidth(elapsedText) + 3;
  const int lineEnd = x0 + PROGRESS_WIDTH - totalWidth - 3;
  u8g2.drawStr(x0, 63, elapsedText);
  u8g2.drawStr(x0 + PROGRESS_WIDTH - totalWidth, 63, totalText);
  if (lineEnd > lineX) {
    u8g2.drawHLine(lineX, 60, lineEnd - lineX);
    const int elapsed = scaled(lineEnd - lineX);
    if (elapsed > 0) u8g2.drawBox(lineX, 59, elapsed, 2);
  }
}

void handleProgressStylePayload(const uint8_t *payload, size_t length) {
  String cmd((const char *)payload, length);
  cmd.trim();
  cmd.toUpperCase();
  if (cmd == "ZEIT" || cmd == "TIME" || cmd == "6") {
    progressStyle = PROGRESS_STYLE_TIME;
  } else if (cmd == "LINIE" || cmd == "LINE" || cmd == "3") {
    progressStyle = PROGRESS_STYLE_LINE;
  }
  prefs.putUChar("pstyle", progressStyle);
  needsRedraw = true;
  publishProgressStyle();
}

void publishProgressStyle() {
  if (!mqttClient.connected()) {
    return;
  }
  const String topic = String(MQTT_TOPIC_BASE) + "/progress_style/state";
  mqttClient.publish(topic.c_str(), progressStyle == PROGRESS_STYLE_TIME ? "Zeit" : "Linie", true);
}

// All screens that follow the live audio stream.
void drawAnimatedScreen(uint32_t now) {
  const DisplayView screen = screenView();
  const bool audioLive = playbackActive && visualizerLastPayloadMs != 0 &&
                         (now - visualizerLastPayloadMs) <= VISUALIZER_STALE_MS &&
                         (visualizerRms > VISUALIZER_NOISE_FLOOR || visualizerPeak > VISUALIZER_NOISE_FLOOR);

  bool animating = false;
  u8g2.clearBuffer();
  if (screen == VIEW_ART) {
    drawArtView(now, audioLive);
    animating = true;
  } else if (screen == VIEW_SWARM) {
    drawSwarmView(now, audioLive);
    animating = true;
  } else if (screen == VIEW_RIBBON) {
    drawRibbonView(now, audioLive);
    animating = true;
  } else if (screen == VIEW_ORB) {
    drawOrbView(now, audioLive);
    animating = true;
  } else if (screen == VIEW_METER) {
    animating = drawMeterView(now, audioLive);
  } else {
    drawVisualizerTitle();
    if (audioLive) {
      animating = updateVisualizerLevels(true);
      drawVisualizerBars(true);
    }
  }
  u8g2.sendBuffer();

  visualizerAnimating = animating;
  visualizerFrameVisible = true;
  visualizerFrameDirty = false;
  visualizerLastRenderMs = now;
}

// ---------------------------------------------------------------------------
// Mode "Kunst": a flight through stars in which every star reacts to the
// music. While a listening session runs, the light show adds these fields to
// every visualizer frame: bc/bp/bt/bl (beat count, phase, period ms, locked),
// kc/ks (kick count, strength), ic (drop count), ht/en/dv (hats, energy,
// drive, 0..63). Without them the kicks are taken from the bass bands.
// ---------------------------------------------------------------------------
constexpr uint16_t ART_STARS = 120;
constexpr uint32_t ART_FIELDS_STALE_MS = 1000;
constexpr int ART_CENTER_X = 65;  // middle of the usable columns 2..127
constexpr int ART_CENTER_Y = 32;
constexpr int ART_FAR = 16384;    // depth at which stars appear (8.8)

static ArtStar artStars[ART_STARS];
static ArtInput art;
static bool artReady = false;
static int8_t artSin[256];
static uint32_t artRandState = 0x1234ABCD;
static int artEnergy = 0;       // smoothed energy, x16
static int artBoost = 0;        // kick envelope, 0..63
static int artWave = 0;         // radius of the beat ripple in pixels, 0 = none
static int artBandLevel[VISUALIZER_BIN_COUNT] = {0};  // smoothed spectrum, x16

void artReadBeatFields(const char *json, uint32_t now) {
  int beat = 0;
  if (parseJsonIntField(json, "bc", beat)) {
    int kick = art.kickCount, strength = 0, impact = art.impactCount, value = 0;
    parseJsonIntField(json, "kc", kick);
    parseJsonIntField(json, "ks", strength);
    parseJsonIntField(json, "ic", impact);

    // Counters only mean something relative to the previous frame.
    if (art.fields && (now - art.fieldsMs) < ART_FIELDS_STALE_MS) {
      if (kick != art.kickCount) {
        const int pulse = constrain(strength, 16, 63);
        if (pulse > art.kickPulse) art.kickPulse = pulse;
      }
      if (impact != art.impactCount) art.impactPulse = true;
      if (beat != art.beatCount) art.beatPulse = true;
    }
    art.beatCount = beat;
    art.kickCount = kick;
    art.impactCount = impact;
    if (parseJsonIntField(json, "ht", value)) art.hat = constrain(value, 0, 63);
    if (parseJsonIntField(json, "en", value)) art.energy = constrain(value, 0, 63);
    if (parseJsonIntField(json, "dv", value)) art.drive = constrain(value, 0, 63);
    if (parseJsonIntField(json, "nt", value)) {
      value = constrain(value, 0, 63);
      if (value > art.note + 12) art.snarePulse = true;
      art.note = value;
    }
    if (parseJsonIntField(json, "vo", value)) art.vocal = constrain(value, 0, 63);
    if (parseJsonIntField(json, "bu", value)) art.build = constrain(value, 0, 63);
    if (parseJsonIntField(json, "bs", value)) art.bass = constrain(value, 0, 63);
    if (parseJsonIntField(json, "tr", value)) art.treble = constrain(value, 0, 63);
    art.fields = true;
    art.fieldsMs = now;
    return;
  }

  // No listening session: take kicks from the bass bands.
  static int slowBass = 0;  // x16
  static int lastBass = 0;
  static uint32_t lastKickMs = 0;
  const int bass = (visualizerTargetBins[0] + visualizerTargetBins[1] + visualizerTargetBins[2]) / 3;
  if (bass * 16 > slowBass + 96 && bass > lastBass + 2 && (now - lastKickMs) > 160) {
    const int pulse = constrain((bass - slowBass / 16) * 3, 16, 63);
    if (pulse > art.kickPulse) art.kickPulse = pulse;
    art.beatPulse = true;
    lastKickMs = now;
  }
  slowBass += (bass * 16 - slowBass) / 8;
  lastBass = bass;

  art.fields = false;
  art.note = 0;
  art.vocal = 0;
  art.build = 0;
  art.bass = bass;
  art.treble = (visualizerTargetBins[12] + visualizerTargetBins[13]) / 2;
  art.energy = visualizerRms;
  art.drive = visualizerRms;
  art.hat = (visualizerTargetBins[12] + visualizerTargetBins[13] +
             visualizerTargetBins[14] + visualizerTargetBins[15]) / 4;
}

static uint32_t artRand() {
  artRandState ^= artRandState << 13;
  artRandState ^= artRandState >> 17;
  artRandState ^= artRandState << 5;
  return artRandState;
}

static int artRandRange(int n) {
  return static_cast<int>(artRand() % static_cast<uint32_t>(n));
}

static void artPixel(int x, int y) {
  if (x >= X_OFFSET && x < 128 && y >= 0 && y < 64) {
    u8g2.drawPixel(x, y);
  }
}

static void artLine(int x0, int y0, int x1, int y1) {
  const int dx = x1 - x0;
  const int dy = y1 - y0;
  const int steps = max(abs(dx), abs(dy));
  if (steps == 0) {
    artPixel(x1, y1);
    return;
  }
  for (int i = 0; i <= steps; i++) {
    artPixel(x0 + dx * i / steps, y0 + dy * i / steps);
  }
}

static void artSpawnStar(ArtStar &star, bool anyDepth) {
  star.x = artRandRange(8192) - 4096;
  star.y = artRandRange(4096) - 2048;
  star.z = anyDepth ? 1024 + artRandRange(ART_FAR - 1024) : ART_FAR;
  star.band = artRandRange(VISUALIZER_BIN_COUNT);
  star.flare = 0;
}

static void artUpdateBands(bool audioLive) {
  for (uint8_t i = 0; i < VISUALIZER_BIN_COUNT; i++) {
    const int target = audioLive ? visualizerTargetBins[i] * 16 : 0;
    artBandLevel[i] += (target - artBandLevel[i]) / (target > artBandLevel[i] ? 2 : 6);
  }
}

static void artPrepare() {
  if (artReady) {
    return;
  }
  for (int i = 0; i < 256; i++) {
    artSin[i] = static_cast<int8_t>(lroundf(sinf(i * 0.02454369f) * 127.0f));
  }
  for (uint16_t i = 0; i < ART_STARS; i++) {
    artSpawnStar(artStars[i], true);
  }
  artReady = true;
}

// Everything on screen is a star, and the music only ever acts on the stars:
//   energy    - flight speed, number of stars
//   kick      - a push forward, all stars stretch into streaks
//   beat      - a ripple runs from the middle outwards; the stars it reaches
//               flare up and jump ahead, stronger on every fourth beat
//   bands     - every star listens to one frequency band and stretches and
//               brightens with it
//   hats      - single stars twinkle
//   voice     - a wave runs through the field and lifts the stars
//   timbre    - the flight leans to the side as the sound gets brighter or darker
//   build-up  - the stars are drawn towards the middle and start to tremble
//   drop      - they burst apart and all flare at once
//   new track - a jump through hyperspace
//   pause     - the flight stops and the stars sink slowly
void drawArtView(uint32_t now, bool audioLive) {
  (void)now;
  static int build = 0, vocal = 0;       // smoothed, x16
  static int burst = 0;                  // extra zoom after a drop
  static int leanFast = 0, leanSlow = 0; // treble minus bass, x16
  static bool waveStrong = false;
  static uint8_t wavePhase = 0;

  artPrepare();

  // Take the events that arrived since the last frame.
  const int kick = audioLive ? art.kickPulse : 0;
  const bool beat = audioLive && art.beatPulse;
  const bool impact = audioLive && art.impactPulse;
  art.kickPulse = 0;
  art.beatPulse = false;
  art.snarePulse = false;
  art.impactPulse = false;

  artEnergy += ((audioLive ? art.energy : 0) * 16 - artEnergy) / 6;
  build += ((audioLive ? art.build : 0) * 16 - build) / 8;
  vocal += ((audioLive ? art.vocal : 0) * 16 - vocal) / 8;
  const int lean = audioLive ? (art.treble - art.bass) * 16 : leanSlow;
  leanFast += (lean - leanFast) / 16;
  leanSlow += (lean - leanSlow) / 256;

  artBoost = artBoost * 7 / 8;
  if (kick > artBoost) {
    artBoost = kick;
  }
  burst = burst * 7 / 8;
  if (impact) {
    artBoost = 63;
    burst = 150;
  }
  const bool jumpStart = artJump == ART_JUMP_FRAMES;
  if (artJump > 0) {
    artJump--;
    artBoost = 63;
  }
  artUpdateBands(audioLive);

  if (beat) {
    artWave = 1;
    waveStrong = art.fields && (art.beatCount % 4) == 0;
  }
  const int waveFrom = artWave;
  if (artWave > 0) {
    artWave += 5 + artWave / 10;
    if (artWave > 80) {
      artWave = 0;
    }
  }
  const int waveTo = artWave > 0 ? artWave : (waveFrom > 0 ? 81 : 0);

  for (int i = audioLive ? art.hat / 10 : 0; i > 0; i--) {
    ArtStar &star = artStars[artRandRange(ART_STARS)];
    if (star.flare < 2) star.flare = 2;
  }

  const bool flying = audioLive || artJump > 0;
  const int step = flying ? 40 + artEnergy / 4 + artBoost * 9 : 8;
  const int active = 50 + artEnergy * (ART_STARS - 50) / 1008;
  const int zoom = 256 - build * 100 / 1008 + burst;
  const int tremble = build / 330;  // 0..3 pixels
  const int centerX = ART_CENTER_X + constrain((leanFast - leanSlow) * 22 / 1008, -14, 14);
  const int waveHeight = min(24, vocal * 60 / 1008);  // 0..24: up to 6 pixels up and down
  wavePhase += 5;

  for (uint16_t i = 0; i < ART_STARS; i++) {
    ArtStar &star = artStars[i];
    if (star.z == 0) {  // parked while the music is quiet
      if (i >= active) {
        continue;
      }
      artSpawnStar(star, !flying);
    }
    if (impact || jumpStart) {
      star.flare = 5;
    }

    const int zOld = star.z;
    int x0 = centerX + star.x * zoom / zOld;
    int y0 = ART_CENTER_Y + star.y * zoom / zOld;

    // Beat ripple: octagonal distance is close enough to a circle here.
    int push = 0;
    if (waveFrom > 0) {
      const int ax = abs(x0 - centerX);
      const int ay = abs(y0 - ART_CENTER_Y);
      const int distance = max(ax, ay) + min(ax, ay) / 2;
      if (distance >= waveFrom && distance < waveTo) {
        star.flare = waveStrong ? 5 : 3;
        push = zOld / (waveStrong ? 7 : 12);
      }
    }

    if (!flying) {
      star.y += 14;
    }

    const int zNew = zOld - step - push;
    int x1 = zNew >= 256 ? centerX + star.x * zoom / zNew : -1;
    int y1 = zNew >= 256 ? ART_CENTER_Y + star.y * zoom / zNew : -1;
    if (x1 < X_OFFSET || x1 > 127 || y1 < 0 || y1 > 63) {
      if (i >= active) {
        star.z = 0;
      } else {
        artSpawnStar(star, !flying);
      }
      continue;
    }
    star.z = zNew;

    if (waveHeight > 0) {
      const int lift = artSin[static_cast<uint8_t>(x1 * 3 + wavePhase)] * waveHeight / 508;
      y0 += lift;
      y1 += lift;
    }
    if (tremble > 0) {
      const int dx = artRandRange(2 * tremble + 1) - tremble;
      const int dy = artRandRange(2 * tremble + 1) - tremble;
      x0 += dx;
      x1 += dx;
      y0 += dy;
      y1 += dy;
    }

    // The star's own band stretches its trail (x16: 16 = just the movement).
    const int level = artBandLevel[star.band] / 16;  // 0..63
    const int stretch = 16 + level / 3;
    artLine(x1 - (x1 - x0) * stretch / 16, y1 - (y1 - y0) * stretch / 16, x1, y1);

    const bool near = zNew < 3000;
    if (star.flare > 0) {
      star.flare--;
      artPixel(x1 - 1, y1);
      artPixel(x1 + 1, y1);
      artPixel(x1, y1 - 1);
      artPixel(x1, y1 + 1);
    } else if (near || level > 30) {
      artPixel(x1 + 1, y1);
      if (near && level > 30) {
        artPixel(x1, y1 + 1);
        artPixel(x1 + 1, y1 + 1);
      }
    }
  }
}

// ---------------------------------------------------------------------------
// Three more scenes made of single dots, in the spirit of a music player's
// visualizer: "Schwarm", "Bänder" and "Kugel". They use the same music data
// as the stars.
// ---------------------------------------------------------------------------
constexpr uint16_t FX_DOTS = 300;
static int16_t fxX[FX_DOTS], fxY[FX_DOTS], fxVX[FX_DOTS], fxVY[FX_DOTS];
static int fxKick = 0;  // events of this frame
static bool fxBeat = false, fxSnare = false, fxImpact = false, fxTrack = false;
static int fxEnergy = 0, fxVocal = 0;  // smoothed, x16

// Collects what happened in the music since the last frame.
static void fxBegin(bool audioLive) {
  artPrepare();
  fxKick = audioLive ? art.kickPulse : 0;
  fxBeat = audioLive && art.beatPulse;
  fxSnare = audioLive && art.snarePulse;
  fxImpact = audioLive && art.impactPulse;
  fxTrack = artTrackChanged;
  art.kickPulse = 0;
  art.beatPulse = false;
  art.snarePulse = false;
  art.impactPulse = false;
  artTrackChanged = false;
  fxEnergy += ((audioLive ? art.energy : 0) * 16 - fxEnergy) / 6;
  fxVocal += ((audioLive ? art.vocal : 0) * 16 - fxVocal) / 8;
  artUpdateBands(audioLive);
}

// Sine with a full turn = 65536, result -32512..32512.
static int fxSin(int32_t angle) {
  const uint8_t index = (angle >> 8) & 0xFF;
  const int fraction = angle & 0xFF;
  const int from = artSin[index];
  const int to = artSin[static_cast<uint8_t>(index + 1)];
  return from * 256 + (to - from) * fraction;
}

// Average level (0..63) of a range of spectrum bands.
static int fxBands(uint8_t first, uint8_t last) {
  int sum = 0;
  for (uint8_t i = first; i <= last; i++) {
    sum += artBandLevel[i];
  }
  return sum / (16 * (last - first + 1));
}

// Scene "Schwarm": three swarms of dots circle around invisible centres that
// wander across the screen.
//   energy    - how fast the centres wander
//   kick      - pushes every dot away from its centre; the swarms breathe
//   snare     - gives the swarms a spin
//   bands     - every dot listens to one band and gets restless with it
//   beat      - every eighth beat a part of the dots changes to another swarm
//   voice     - the centres wander further apart
//   drop, new track - the swarms burst and gather again
void drawSwarmView(uint32_t now, bool audioLive) {
  (void)now;
  static bool ready = false;
  static uint16_t path = 0;
  static uint8_t beats = 0, shift = 0;

  fxBegin(audioLive);
  if (!ready) {
    for (uint16_t i = 0; i < FX_DOTS; i++) {
      fxX[i] = artRandRange(4001) - 2000;
      fxY[i] = artRandRange(4001) - 2000;
      fxVX[i] = -fxY[i] / 12;
      fxVY[i] = fxX[i] / 12;
    }
    ready = true;
  }
  if ((fxBeat && ++beats >= 8) || fxImpact || fxTrack) {
    shift++;
    beats = 0;
  }

  path += 20 + fxEnergy / 10;
  const int reach = 1900 + fxVocal;  // 1/64 pixel
  int centreX[3], centreY[3];
  for (int k = 0; k < 3; k++) {
    centreX[k] = fxSin(static_cast<int32_t>(path) * (k + 2) + k * 21845) / 64 * reach / 508;
    centreY[k] = fxSin(static_cast<int32_t>(path) * (4 - k) + k * 30000 + 9000) / 64 * reach / 508;
  }
  const int burst = (fxImpact || fxTrack) ? 400 : 0;

  for (uint16_t i = 0; i < FX_DOTS; i++) {
    const int k = (i + ((i & 4) ? shift : 0)) % 3;
    const int dx = fxX[i] - centreX[k];
    const int dy = fxY[i] - centreY[k];
    const int distance = abs(dx) + abs(dy) + 64;
    const int spring = 16 + (i * 7) % 24;  // every dot swings at its own pace
    int vx = fxVX[i] - dx * spring / 4096;
    int vy = fxVY[i] - dy * spring / 4096;
    const int push = fxKick + burst;
    if (push > 0) {
      vx += dx * push / distance;
      vy += dy * push / distance;
    }
    if (fxSnare) {
      vx -= dy * 70 / distance;
      vy += dx * 70 / distance;
    }
    const int restless = artBandLevel[i % VISUALIZER_BIN_COUNT] / 100 + 2;
    vx += artRandRange(2 * restless + 1) - restless;
    vy += artRandRange(2 * restless + 1) - restless;
    vx -= vx / 24;
    vy -= vy / 24;
    vx = constrain(vx, -700, 700);
    vy = constrain(vy, -700, 700);
    const int x = fxX[i] + vx;
    const int y = fxY[i] + vy;
    fxVX[i] = vx;
    fxVY[i] = vy;
    fxX[i] = constrain(x, -12000, 12000);
    fxY[i] = constrain(y, -12000, 12000);
    // The space is square; drawn at half height it reads as tilted discs.
    artPixel(ART_CENTER_X + fxX[i] / 64, ART_CENTER_Y + fxY[i] / 128);
  }
}

// Scene "Bänder": three dotted ribbons flow along curves that keep changing
// shape.
//   bands     - bass, mids and treble each own a ribbon: it flows faster and
//               ripples with its band
//   energy    - overall flow and how fast the curves change
//   kick      - the curves swell
//   snare     - the ribbons leap ahead
//   hats      - dots of the ribbons scatter
//   drop, new track - a big swell
void drawRibbonView(uint32_t now, bool audioLive) {
  (void)now;
  static uint16_t head[3] = {0, 20000, 41000};
  static uint16_t morph = 0;
  static int swell = 0;
  constexpr int RIBBON_DOTS = FX_DOTS / 3;

  fxBegin(audioLive);
  morph += 25 + fxEnergy / 20;
  swell = swell * 7 / 8;
  if (fxKick > swell) swell = fxKick;
  if (fxImpact || fxTrack) swell = 110;
  const int scatter = audioLive ? art.hat / 6 : 0;  // percent of dots that jump

  for (int r = 0; r < 3; r++) {
    const int level = r == 0 ? fxBands(0, 3) : (r == 1 ? fxBands(5, 9) : fxBands(11, 15));
    head[r] += 150 + fxEnergy / 3 + level * 8 + (fxSnare ? 5000 : 0);
    const int32_t shape = static_cast<int32_t>(morph) * (r + 1);
    for (int j = 0; j < RIBBON_DOTS; j++) {
      const int32_t u = static_cast<int32_t>(head[r]) - j * 300;
      int x = fxSin(u + r * 21845) / 64 * (40 + swell / 4) +
              fxSin(u * 2 + shape) / 64 * (10 + swell / 3) +
              fxSin(u * 5 + shape * 3) / 64 * level / 12;
      int y = fxSin(u + 16384 + shape + r * 9000) / 64 * 15 +
              fxSin(u * 2 + shape * 2) / 64 * (7 + swell / 6) +
              fxSin(u * 5 + 16384 + shape * 3) / 64 * level / 12;
      x = ART_CENTER_X + x / 508;
      y = ART_CENTER_Y + y / 508;
      if (scatter > 0 && artRandRange(100) < scatter) {
        x += artRandRange(7) - 3;
        y += artRandRange(7) - 3;
      }
      artPixel(x, y);
    }
  }
}

// Scene "Kugel": a ball of dots with a ring around it turns in space.
//   energy    - how fast it turns
//   kick      - the ball pumps
//   bands     - the ball bulges at the height of each band (bass at the
//               bottom, treble at the top); the ring widens with the bass
//   snare     - a whip of extra rotation
//   hats      - single dots pop out
//   voice     - the axis tips back and forth
//   drop, new track - the ball bursts and pulls itself together again
void drawOrbView(uint32_t now, bool audioLive) {
  (void)now;
  constexpr uint16_t BALL = 280;
  constexpr uint16_t RING = 70;
  static int8_t unitX[BALL + RING], unitY[BALL + RING], unitZ[BALL + RING];
  static bool ready = false;
  static uint16_t spin = 0, sway = 0;
  static int pump = 0, whip = 0, blast = 0;

  fxBegin(audioLive);
  if (!ready) {
    for (uint16_t i = 0; i < BALL; i++) {  // evenly spread over a sphere
      const float y = 1.0f - 2.0f * (i + 0.5f) / BALL;
      const float radius = sqrtf(1.0f - y * y);
      const float angle = i * 2.3999632f;
      unitX[i] = static_cast<int8_t>(lroundf(cosf(angle) * radius * 127.0f));
      unitY[i] = static_cast<int8_t>(lroundf(y * 127.0f));
      unitZ[i] = static_cast<int8_t>(lroundf(sinf(angle) * radius * 127.0f));
    }
    for (uint16_t i = 0; i < RING; i++) {
      const float angle = i * 6.2831853f / RING;
      unitX[BALL + i] = static_cast<int8_t>(lroundf(cosf(angle) * 127.0f));
      unitY[BALL + i] = 0;
      unitZ[BALL + i] = static_cast<int8_t>(lroundf(sinf(angle) * 127.0f));
    }
    ready = true;
  }

  pump = pump * 3 / 4;
  if (fxKick > pump) pump = fxKick;
  whip = whip * 7 / 8;
  if (fxSnare) whip = 1400;
  blast = blast * 15 / 16;
  if (fxImpact || fxTrack) blast = 400;

  spin += 120 + fxEnergy / 3 + whip;
  sway += 90;
  const int tip = 5000 + fxSin(sway) / 16 * (600 + fxVocal * 3) / 2032;  // tilt towards the viewer
  const int spinSin = fxSin(spin) / 256, spinCos = fxSin(spin + 16384) / 256;  // -127..127
  const int tipSin = fxSin(tip) / 256, tipCos = fxSin(tip + 16384) / 256;
  const int ballRadius = (19 + pump / 7) * (256 + blast) / 256;
  const int ringRadius = (36 + fxBands(0, 2) / 5 + pump / 10) * (256 + blast) / 256;
  const int pop = audioLive ? art.hat / 5 : 0;  // percent

  for (uint16_t i = 0; i < BALL + RING; i++) {
    int radius = ringRadius;
    if (i < BALL) {
      const int band = (127 - unitY[i]) * (VISUALIZER_BIN_COUNT - 1) / 254;  // bass at the bottom
      radius = ballRadius + ballRadius * artBandLevel[band] / 2400;
      if (pop > 0 && artRandRange(100) < pop) {
        radius += 5;
      }
    }
    const int x = (unitX[i] * spinCos + unitZ[i] * spinSin) / 127;
    const int depth = (unitZ[i] * spinCos - unitX[i] * spinSin) / 127;
    const int y = (unitY[i] * tipCos - depth * tipSin) / 127;
    const int z = (unitY[i] * tipSin + depth * tipCos) / 127;
    if (i < BALL && z > 12) {
      continue;  // the far side of the ball stays dark
    }
    const int scale = radius * 200 / (200 + z * radius / 127);  // nearer dots sit further out
    artPixel(ART_CENTER_X + x * scale / 127, ART_CENTER_Y - y * scale / 127);
  }
}

// Mode "Meter": one needle driven by the RMS level, with the title below.
bool drawMeterView(uint32_t now, bool audioLive) {
  static int16_t needle = 0;  // 0..1000
  static uint32_t peakAtMs = 0;
  static bool peakSeen = false;

  constexpr int centerX = 64;
  constexpr int centerY = 54;
  constexpr int radius = 40;
  constexpr float degToRad = 0.01745329f;

  const int target = audioLive ? constrain(static_cast<int>(visualizerRms) * 1000 / 40, 0, 1000) : 0;
  const int diff = target - needle;
  if (diff > 0) {
    needle += (diff * 6 + 15) / 16;
  } else if (diff < 0) {
    needle -= ((-diff) * 2 + 15) / 16;
  }

  if (audioLive && visualizerPeak > 45) {
    peakAtMs = now;
    peakSeen = true;
  }
  const bool peakLit = peakSeen && (now - peakAtMs) < 400;

  // Scale arc, thicker in the "red" zone on the right.
  for (int angle = -50; angle < 50; angle += 5) {
    const float a1 = angle * degToRad;
    const float a2 = (angle + 5) * degToRad;
    const uint8_t rings = angle >= 25 ? 3 : 1;
    for (uint8_t ring = 0; ring < rings; ring++) {
      const int r = radius + ring;
      u8g2.drawLine(centerX + lroundf(r * sinf(a1)), centerY - lroundf(r * cosf(a1)),
                    centerX + lroundf(r * sinf(a2)), centerY - lroundf(r * cosf(a2)));
    }
  }

  static const int8_t tickAngles[] = {-50, -25, 0, 25, 50};
  static const char *const tickLabels[] = {"-20", "-10", "-5", "0", "+3"};
  u8g2.setFont(u8g2_font_4x6_tf);
  for (uint8_t i = 0; i < 5; i++) {
    const float a = tickAngles[i] * degToRad;
    const float s = sinf(a);
    const float c = cosf(a);
    u8g2.drawLine(centerX + lroundf(radius * s), centerY - lroundf(radius * c),
                  centerX + lroundf((radius + 4) * s), centerY - lroundf((radius + 4) * c));
    const int labelWidth = u8g2.getStrWidth(tickLabels[i]);
    u8g2.drawStr(centerX + lroundf((radius + 9) * s) - labelWidth / 2,
                 centerY - lroundf((radius + 9) * c) + 3, tickLabels[i]);
  }

  const float needleAngle = (-50.0f + needle * 0.1f) * degToRad;
  const float s = sinf(needleAngle);
  const float c = cosf(needleAngle);
  const int x1 = centerX + lroundf(10 * s);
  const int y1 = centerY - lroundf(10 * c);
  const int x2 = centerX + lroundf((radius - 2) * s);
  const int y2 = centerY - lroundf((radius - 2) * c);
  u8g2.drawLine(x1, y1, x2, y2);
  u8g2.drawLine(x1 + 1, y1, x2 + 1, y2);

  u8g2.setFont(u8g2_font_6x10_tf);
  u8g2.drawStr(4, 50, "VU");
  if (peakLit) {
    u8g2.drawDisc(120, 46, 3);
  } else {
    u8g2.drawCircle(120, 46, 3);
  }

  if (currentTitle.length()) {
    const String title = truncateTextToWidth(currentTitle, 124);
    const int width = u8g2.getUTF8Width(title.c_str());
    u8g2.drawUTF8(max(0, (128 - width) / 2), 62, title.c_str());
  }

  return needle != target || peakLit;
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

// Moves the displayed levels towards the latest frame (fast attack, slower
// release). Returns true while they are still moving.
bool updateVisualizerLevels(bool audioLive) {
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
  }

  return stillAnimating;
}

uint8_t visualizerLevel(uint8_t index) {
  return constrain((visualizerDisplayBins[index] + (VISUALIZER_VALUE_SCALE / 2)) / VISUALIZER_VALUE_SCALE, 0,
                   VISUALIZER_MAX_VALUE);
}

void drawVisualizerBars(bool audioLive) {
  constexpr uint8_t barWidth = 6;
  constexpr uint8_t barPitch = 8;
  constexpr uint8_t startX = 2;
  constexpr uint8_t centerY = 39;
  constexpr uint8_t maxHalfHeight = 24;
  (void)audioLive;

  for (uint8_t i = 0; i < VISUALIZER_BIN_COUNT; i++) {
    const uint8_t halfHeight = map(visualizerLevel(i), 0, VISUALIZER_MAX_VALUE, 0, maxHalfHeight);
    if (halfHeight < 2) {
      continue;
    }

    const uint8_t x = startX + i * barPitch;
    const uint8_t top = centerY - halfHeight;
    const uint8_t totalHeight = halfHeight * 2;
    drawVisualizerPill(x, top, barWidth, totalHeight);
  }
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
  visualizerDiagPackets = 0;
  visualizerDiagSeqDrops = 0;
  visualizerDiagSlowFrames = 0;
  visualizerDiagMaxGapMs = 0;
  visualizerLastArrivalMs = 0;
  visualizerLastDiagMs = 0;
  visualizerLastSeq = -1;
  visualizerSeqStep = 0;
  pendingVisualizerLogAvailable = false;
}

void blankVisualizerDisplay() {
  if (screenUsesVisualizer() && !displaySleeping) {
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

  artReadBeatFields(json, millis());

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
