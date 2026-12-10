#include <Arduino.h>
#include <Wire.h>
#include <Adafruit_GFX.h>
#include <Adafruit_SSD1306.h>
#include <DHT.h>
#include <PZEM004Tv30.h>
#include <OneWire.h>
#include <DallasTemperature.h>

// ================== KONFIGURASI OLED ==================
// SSD1306 128x64 I2C (SDA = 21, SCL = 22 default ESP32)
#define SCREEN_W   128
#define SCREEN_H   64
#define OLED_ADDR  0x3C
Adafruit_SSD1306 display(SCREEN_W, SCREEN_H, &Wire, -1);

// ================== KONFIGURASI ANEMOMETER ==================
// ================== LABEL POSISI ==================
// Urutan channel untuk anemometer & DHT22: Atas 1, Atas 2, Bawah 1, Bawah 2
const char *POS_LABEL[4] = {"Atas1", "Atas2", "Bawah1", "Bawah2"};  // OLED & Serial teks
const char *POS_KEY[4]   = {"atas1", "atas2", "bawah1", "bawah2"};  // nama kolom CSV

// Atas1 -> 13 | Atas2 -> 14 | Bawah1 -> 12 | Bawah2 -> 27
const uint8_t NUM_ANEMO = 4;
const uint8_t ANEMO_PINS[NUM_ANEMO] = {13, 14, 12, 27};

// Pembagi tegangan di PCB: R_seri = 1k, R_ground = 2k
// V_sensor = V_pin * (3 / 2)
const float DIVIDER_FACTOR = 1.5f;

// Konversi tegangan -> kecepatan angin (SESUAIKAN DENGAN DATASHEET SENSOR)
// Contoh: sensor 0-5 V = 0-30 m/s
const float ANEMO_V_MAX  = 5.0f;
const float ANEMO_WS_MAX = 30.0f;

// Kalibrasi titik nol: V_sensor saat anemometer DIAM
// Urutan: {Atas1, Atas2, Bawah1, Bawah2}
const float ANEMO_V_ZERO[NUM_ANEMO] = {0.5f, 0.5f, 0.5f, 0.5f};
const float ANEMO_DEADBAND = 0.05f;  // toleransi noise (V)

const int ANEMO_SAMPLES = 16;

// ================== KONFIGURASI DHT22 ==================
const uint8_t NUM_DHT = 4;
// Atas1 -> 25 | Atas2 -> 23 | Bawah1 -> 18 | Bawah2 -> 19
const uint8_t DHT_PINS[NUM_DHT] = {25, 23, 18, 19};
DHT dht[NUM_DHT] = {
  DHT(25, DHT22),  // Atas 1
  DHT(23, DHT22),  // Atas 2
  DHT(18, DHT22),  // Bawah 1
  DHT(19, DHT22)   // Bawah 2
};

// ================== KONFIGURASI DS18B20 ==================
// 4 sensor DS18B20 dalam satu bus OneWire di GPIO 4
// (pastikan ada resistor pull-up 4,7k dari DATA ke 3,3V)
#define ONEWIRE_PIN 4
const uint8_t NUM_DS = 4;
const uint8_t DS_RESOLUTION = 12;   // 9-12 bit, 12 bit = 0,0625 C (konversi 750 ms)
OneWire oneWire(ONEWIRE_PIN);
DallasTemperature dsSensors(&oneWire);
DeviceAddress dsAddr[NUM_DS];
uint8_t dsFound = 0;

// ================== KONFIGURASI PZEM-004T v3.0 ==================
// UART2: PZEM TX -> ESP32 RX (GPIO 16), PZEM RX -> ESP32 TX (GPIO 17)
#define PZEM_RX_PIN 16
#define PZEM_TX_PIN 17
PZEM004Tv30 pzem(Serial2, PZEM_RX_PIN, PZEM_TX_PIN);

// ================== DATA BERSAMA ==================
struct SensorData {
  float anemoRaw[NUM_ANEMO];
  float anemoPinV[NUM_ANEMO];
  float anemoSensorV[NUM_ANEMO];
  float windMs[NUM_ANEMO];
  float temp[NUM_DHT];
  float hum[NUM_DHT];
  bool  dhtOk[NUM_DHT];
  // DS18B20
  float dsTemp[NUM_DS];
  bool  dsOk[NUM_DS];
  // PZEM
  float pzVoltage;    // V
  float pzCurrent;    // A
  float pzPower;      // W
  float pzEnergy;     // kWh
  float pzFrequency;  // Hz
  float pzPf;         // power factor
  bool  pzemOk;
};

SensorData sensorData;
SemaphoreHandle_t dataMutex;

// ================== INTERVAL TASK (ms) ==================
const uint32_t ANEMO_INTERVAL   = 200;   // baca anemometer
const uint32_t DHT_INTERVAL     = 2500;  // DHT22 minimal 2 detik
const uint32_t DS_INTERVAL      = 1000;  // baca DS18B20
const uint32_t PZEM_INTERVAL    = 1000;  // baca PZEM
const uint32_t DISPLAY_REFRESH  = 250;   // refresh OLED
const uint32_t PAGE_SWITCH      = 3000;  // ganti halaman OLED
const uint32_t SERIAL_INTERVAL  = 1000;  // kirim data ke Serial

// ================== MODE SERIAL ==================
// 0 = format CSV untuk GUI Python (baris diawali "DATA,")
// 1 = format teks mudah dibaca untuk debugging di Serial Monitor
#define SERIAL_DEBUG 0

// ================== FUNGSI BANTU ==================
float voltToWind(uint8_t ch, float v) {
  float vz = ANEMO_V_ZERO[ch];
  if (v <= vz + ANEMO_DEADBAND) return 0.0f;
  if (v >= ANEMO_V_MAX) return ANEMO_WS_MAX;
  return (v - vz) * ANEMO_WS_MAX / (ANEMO_V_MAX - vz);
}

void copyData(SensorData &out) {
  if (xSemaphoreTake(dataMutex, pdMS_TO_TICKS(50)) == pdTRUE) {
    out = sensorData;
    xSemaphoreGive(dataMutex);
  }
}

// ================== INISIALISASI DS18B20 ==================
void initDS18B20() {
  dsSensors.begin();
  dsSensors.setWaitForConversion(false);  // non-blocking

  uint8_t total = dsSensors.getDeviceCount();
  dsFound = 0;
  for (uint8_t i = 0; i < total && dsFound < NUM_DS; i++) {
    if (dsSensors.getAddress(dsAddr[dsFound], i)) {
      dsSensors.setResolution(dsAddr[dsFound], DS_RESOLUTION);
      dsFound++;
    }
  }
}

void printDsAddresses() {
  Serial.printf("#INFO,DS18B20 ditemukan: %u dari %u\n", dsFound, NUM_DS);
  for (uint8_t i = 0; i < dsFound; i++) {
    Serial.printf("#INFO,DS%u alamat: ", i + 1);
    for (uint8_t b = 0; b < 8; b++) Serial.printf("%02X", dsAddr[i][b]);
    Serial.println();
  }
}

// ================== ANIMASI LOADING ==================
void drawLoading(int percent, const char *msg) {
  display.clearDisplay();

  // Judul
  display.setTextSize(2);
  display.setTextColor(SSD1306_WHITE);
  display.setCursor(10, 2);
  display.print("DATALOG");

  // Spinner kecil di pojok kanan atas
  const char spin[4] = {'|', '/', '-', '\\'};
  display.setTextSize(1);
  display.setCursor(118, 6);
  display.print(spin[(percent / 3) % 4]);

  // Pesan status
  display.setCursor(0, 26);
  display.print(msg);

  // Bingkai progress bar
  const int barX = 4, barY = 40, barW = 120, barH = 10;
  display.drawRoundRect(barX, barY, barW, barH, 3, SSD1306_WHITE);

  // Isi progress bar
  int fillW = map(percent, 0, 100, 0, barW - 4);
  if (fillW > 0) {
    display.fillRoundRect(barX + 2, barY + 2, fillW, barH - 4, 2, SSD1306_WHITE);
  }

  // Persentase
  char buf[8];
  snprintf(buf, sizeof(buf), "%d%%", percent);
  int16_t x1, y1;
  uint16_t w, h;
  display.getTextBounds(buf, 0, 0, &x1, &y1, &w, &h);
  display.setCursor((SCREEN_W - w) / 2, 54);
  display.print(buf);

  display.display();
}

void bootAnimation() {
  for (int p = 0; p <= 100; p += 2) {
    const char *msg;

    if (p < 25)       msg = "Init OLED...";
    else if (p < 50)  msg = "Init ADC anemo...";
    else if (p < 60)  msg = "Init DHT22...";
    else if (p < 72)  msg = "Init DS18B20...";
    else if (p < 84)  msg = "Init PZEM...";
    else if (p < 100) msg = "Start tasks...";
    else              msg = "Siap!";

    // Inisialisasi sensor sungguhan di tengah animasi
    if (p == 26) {
      analogReadResolution(12);
      for (uint8_t i = 0; i < NUM_ANEMO; i++) {
        analogSetPinAttenuation(ANEMO_PINS[i], ADC_11db);
      }
    }
    if (p == 50) {
      for (uint8_t i = 0; i < NUM_DHT; i++) dht[i].begin();
    }
    if (p == 62) {
      initDS18B20();
    }

    drawLoading(p, msg);
    delay(30);  // delay hanya di setup (task belum berjalan)
  }
  delay(400);
}

// ================== TAMPILAN OLED ==================
const uint8_t NUM_PAGES = 4;
void drawHeader(const char *title, uint8_t page, uint8_t totalPage) {
  display.fillRect(0, 0, SCREEN_W, 11, SSD1306_WHITE);
  display.setTextColor(SSD1306_BLACK);
  display.setTextSize(1);
  display.setCursor(2, 2);
  display.print(title);

  // Indikator halaman (titik)
  for (uint8_t i = 0; i < totalPage; i++) {
    int cx = SCREEN_W - 6 - (totalPage - 1 - i) * 8;
    if (i == page) display.fillCircle(cx, 5, 2, SSD1306_BLACK);
    else           display.drawCircle(cx, 5, 2, SSD1306_BLACK);
  }
  display.setTextColor(SSD1306_WHITE);
}

void drawAnemoPage(const SensorData &d) {
  drawHeader("ANEMOMETER", 0, NUM_PAGES);
  char buf[24];
  for (uint8_t i = 0; i < NUM_ANEMO; i++) {
    display.setCursor(0, 15 + i * 12);
    snprintf(buf, sizeof(buf), "%-7s%4.2fV%6.1fm/s",
             POS_LABEL[i], d.anemoSensorV[i], d.windMs[i]);
    display.print(buf);
  }
}

void drawDhtPage(const SensorData &d) {
  drawHeader("DHT22", 1, NUM_PAGES);
  char buf[24];
  for (uint8_t i = 0; i < NUM_DHT; i++) {
    display.setCursor(0, 15 + i * 12);
    if (d.dhtOk[i]) {
      snprintf(buf, sizeof(buf), "%-7s%5.1fC %5.1f%%",
               POS_LABEL[i], d.temp[i], d.hum[i]);
    } else {
      snprintf(buf, sizeof(buf), "%-7s-- ERROR --", POS_LABEL[i]);
    }
    display.print(buf);
  }
}

void drawDsPage(const SensorData &d) {
  drawHeader("DS18B20", 2, NUM_PAGES);
  char buf[24];
  for (uint8_t i = 0; i < NUM_DS; i++) {
    display.setCursor(0, 15 + i * 12);
    if (d.dsOk[i]) {
      snprintf(buf, sizeof(buf), "S%u  %7.2f C", i + 1, d.dsTemp[i]);
    } else {
      snprintf(buf, sizeof(buf), "S%u  -- ERROR --", i + 1);
    }
    display.print(buf);
  }
}

void drawPzemPage(const SensorData &d) {
  drawHeader("PZEM-004T", 3, NUM_PAGES);
  char buf[24];
  if (!d.pzemOk) {
    display.setCursor(0, 30);
    display.print("  -- PZEM ERROR --");
    return;
  }
  display.setCursor(0, 15);
  snprintf(buf, sizeof(buf), "V:%6.1fV F:%4.1fHz", d.pzVoltage, d.pzFrequency);
  display.print(buf);
  display.setCursor(0, 27);
  snprintf(buf, sizeof(buf), "I:%6.3fA PF:%4.2f", d.pzCurrent, d.pzPf);
  display.print(buf);
  display.setCursor(0, 39);
  snprintf(buf, sizeof(buf), "P:%7.1f W", d.pzPower);
  display.print(buf);
  display.setCursor(0, 51);
  snprintf(buf, sizeof(buf), "E:%7.3f kWh", d.pzEnergy);
  display.print(buf);
}

// ================== TASK: ANEMOMETER ==================
void taskAnemo(void *pv) {
  TickType_t lastWake = xTaskGetTickCount();

  for (;;) {
    uint32_t sumRaw[NUM_ANEMO] = {0};
    uint32_t sumMv[NUM_ANEMO]  = {0};

    for (int s = 0; s < ANEMO_SAMPLES; s++) {
      for (uint8_t i = 0; i < NUM_ANEMO; i++) {
        sumRaw[i] += analogRead(ANEMO_PINS[i]);
        sumMv[i]  += analogReadMilliVolts(ANEMO_PINS[i]);
      }
      vTaskDelay(pdMS_TO_TICKS(2));  // non-blocking, CPU bebas untuk task lain
    }

    SensorData tmp;
    for (uint8_t i = 0; i < NUM_ANEMO; i++) {
      tmp.anemoRaw[i]     = sumRaw[i] / (float)ANEMO_SAMPLES;
      tmp.anemoPinV[i]    = (sumMv[i] / (float)ANEMO_SAMPLES) / 1000.0f;
      tmp.anemoSensorV[i] = tmp.anemoPinV[i] * DIVIDER_FACTOR;
      tmp.windMs[i]       = voltToWind(i, tmp.anemoSensorV[i]);
    }

    if (xSemaphoreTake(dataMutex, portMAX_DELAY) == pdTRUE) {
      for (uint8_t i = 0; i < NUM_ANEMO; i++) {
        sensorData.anemoRaw[i]     = tmp.anemoRaw[i];
        sensorData.anemoPinV[i]    = tmp.anemoPinV[i];
        sensorData.anemoSensorV[i] = tmp.anemoSensorV[i];
        sensorData.windMs[i]       = tmp.windMs[i];
      }
      xSemaphoreGive(dataMutex);
    }

    vTaskDelayUntil(&lastWake, pdMS_TO_TICKS(ANEMO_INTERVAL));
  }
}

// ================== TASK: DHT22 ==================
void taskDHT(void *pv) {
  TickType_t lastWake = xTaskGetTickCount();

  for (;;) {
    for (uint8_t i = 0; i < NUM_DHT; i++) {
      float h = dht[i].readHumidity();
      float t = dht[i].readTemperature();
      bool ok = !(isnan(h) || isnan(t));

      if (xSemaphoreTake(dataMutex, portMAX_DELAY) == pdTRUE) {
        sensorData.dhtOk[i] = ok;
        if (ok) {
          sensorData.temp[i] = t;
          sensorData.hum[i]  = h;
        }
        xSemaphoreGive(dataMutex);
      }
      vTaskDelay(pdMS_TO_TICKS(50));  // jeda antar sensor
    }

    vTaskDelayUntil(&lastWake, pdMS_TO_TICKS(DHT_INTERVAL));
  }
}

// ================== TASK: DS18B20 ==================
void taskDS(void *pv) {
  // Waktu konversi sesuai resolusi: 9 bit 94 ms ... 12 bit 750 ms
  const uint32_t convMs = 750 / (1 << (12 - DS_RESOLUTION));
  TickType_t lastWake = xTaskGetTickCount();

  for (;;) {
    dsSensors.requestTemperatures();          // mulai konversi semua sensor
    vTaskDelay(pdMS_TO_TICKS(convMs + 10));   // tunggu tanpa memblokir task lain

    for (uint8_t i = 0; i < NUM_DS; i++) {
      float t = DEVICE_DISCONNECTED_C;
      if (i < dsFound) t = dsSensors.getTempC(dsAddr[i]);
      bool ok = (t != DEVICE_DISCONNECTED_C) && (t != 85.0f);  // 85 = nilai reset/gagal

      if (xSemaphoreTake(dataMutex, portMAX_DELAY) == pdTRUE) {
        sensorData.dsOk[i] = ok;
        if (ok) sensorData.dsTemp[i] = t;
        xSemaphoreGive(dataMutex);
      }
    }

    vTaskDelayUntil(&lastWake, pdMS_TO_TICKS(DS_INTERVAL));
  }
}

// ================== TASK: PZEM ==================
void taskPzem(void *pv) {
  TickType_t lastWake = xTaskGetTickCount();

  for (;;) {
    // Library hanya melakukan 1 transaksi Modbus untuk semua nilai ini
    float v  = pzem.voltage();
    float i  = pzem.current();
    float p  = pzem.power();
    float e  = pzem.energy();
    float f  = pzem.frequency();
    float pf = pzem.pf();
    bool ok = !(isnan(v) || isnan(i) || isnan(p) || isnan(e) || isnan(f) || isnan(pf));

    if (xSemaphoreTake(dataMutex, portMAX_DELAY) == pdTRUE) {
      sensorData.pzemOk = ok;
      if (ok) {
        sensorData.pzVoltage   = v;
        sensorData.pzCurrent   = i;
        sensorData.pzPower     = p;
        sensorData.pzEnergy    = e;
        sensorData.pzFrequency = f;
        sensorData.pzPf        = pf;
      }
      xSemaphoreGive(dataMutex);
    }

    vTaskDelayUntil(&lastWake, pdMS_TO_TICKS(PZEM_INTERVAL));
  }
}

// ================== TASK: OLED ==================
void taskDisplay(void *pv) {
  uint8_t page = 0;
  TickType_t lastSwitch = xTaskGetTickCount();
  SensorData local = {};

  for (;;) {
    if (xTaskGetTickCount() - lastSwitch >= pdMS_TO_TICKS(PAGE_SWITCH)) {
      page = (page + 1) % NUM_PAGES;  // 0 = anemo, 1 = DHT22, 2 = DS18B20, 3 = PZEM
      lastSwitch = xTaskGetTickCount();
    }

    copyData(local);

    display.clearDisplay();
    if (page == 0)      drawAnemoPage(local);
    else if (page == 1) drawDhtPage(local);
    else if (page == 2) drawDsPage(local);
    else                drawPzemPage(local);
    display.display();

    vTaskDelay(pdMS_TO_TICKS(DISPLAY_REFRESH));
  }
}

// ================== TASK: SERIAL ==================
// Format CSV (SERIAL_DEBUG = 0), satu baris per pengiriman:
// DATA,millis,
//      a_atas1_v,a_atas1_ms,a_atas2_v,a_atas2_ms,a_bawah1_v,a_bawah1_ms,a_bawah2_v,a_bawah2_ms,
//      t_atas1,h_atas1,t_atas2,h_atas2,t_bawah1,h_bawah1,t_bawah2,h_bawah2,
//      pz_v,pz_i,pz_p,pz_e,pz_f,pz_pf,ds1,ds2,ds3,ds4
// - a_*_v = tegangan anemometer (V), a_*_ms = kecepatan angin (m/s)
// - t_*   = suhu DHT22 (C), h_* = kelembapan DHT22 (%)
// - pz_v (V), pz_i (A), pz_p (W), pz_e (kWh), pz_f (Hz), pz_pf (power factor)
// - ds* = suhu DS18B20 (C)
// - DHT/PZEM/DS yang gagal dibaca dikirim sebagai "nan"
// Baris yang diawali "#" adalah info/header, abaikan saat parsing data.
// #PINS berisi peta posisi -> GPIO, contoh: dht_bawah1=18 artinya kolom t_bawah1,h_bawah1 = DHT di GPIO 18.
// Kirim karakter 'H' dari PC untuk meminta #HEADER, #PINS, dan alamat DS dikirim ulang.
void printSerialHeader() {
  Serial.print("#HEADER,millis");
  for (uint8_t i = 0; i < NUM_ANEMO; i++) Serial.printf(",a_%s_v,a_%s_ms", POS_KEY[i], POS_KEY[i]);
  for (uint8_t i = 0; i < NUM_DHT; i++)   Serial.printf(",t_%s,h_%s", POS_KEY[i], POS_KEY[i]);
  Serial.print(",pz_v,pz_i,pz_p,pz_e,pz_f,pz_pf");
  for (uint8_t i = 0; i < NUM_DS; i++) Serial.printf(",ds%u", i + 1);
  Serial.println();
}

void printPinMap() {
  Serial.print("#PINS");
  for (uint8_t i = 0; i < NUM_ANEMO; i++) Serial.printf(",anemo_%s=%u", POS_KEY[i], ANEMO_PINS[i]);
  for (uint8_t i = 0; i < NUM_DHT; i++)   Serial.printf(",dht_%s=%u", POS_KEY[i], DHT_PINS[i]);
  Serial.printf(",ds_bus=%u,pzem_rx=%u,pzem_tx=%u", ONEWIRE_PIN, PZEM_RX_PIN, PZEM_TX_PIN);
  Serial.println();
}

void printAllInfo() {
  printSerialHeader();
  printPinMap();
  printDsAddresses();
}

void taskSerial(void *pv) {
  SensorData local = {};

#if SERIAL_DEBUG == 0
  printSerialHeader();
  printPinMap();
#endif

  for (;;) {
    // Perintah dari GUI: 'H' = kirim ulang header, peta pin, dan alamat DS
    while (Serial.available()) {
      char c = Serial.read();
      if (c == 'H' || c == 'h') printAllInfo();
    }

    copyData(local);

#if SERIAL_DEBUG == 0
    // ---------- Format CSV untuk GUI Python ----------
    char line[384];
    int n = snprintf(line, sizeof(line), "DATA,%lu", (unsigned long)millis());
    for (uint8_t i = 0; i < NUM_ANEMO; i++) {
      n += snprintf(line + n, sizeof(line) - n, ",%.3f,%.2f",
                    local.anemoSensorV[i], local.windMs[i]);
    }
    for (uint8_t i = 0; i < NUM_DHT; i++) {
      if (local.dhtOk[i]) {
        n += snprintf(line + n, sizeof(line) - n, ",%.1f,%.1f", local.temp[i], local.hum[i]);
      } else {
        n += snprintf(line + n, sizeof(line) - n, ",nan,nan");
      }
    }
    if (local.pzemOk) {
      n += snprintf(line + n, sizeof(line) - n, ",%.1f,%.3f,%.1f,%.3f,%.1f,%.2f",
                    local.pzVoltage, local.pzCurrent, local.pzPower,
                    local.pzEnergy, local.pzFrequency, local.pzPf);
    } else {
      n += snprintf(line + n, sizeof(line) - n, ",nan,nan,nan,nan,nan,nan");
    }
    for (uint8_t i = 0; i < NUM_DS; i++) {
      if (local.dsOk[i]) n += snprintf(line + n, sizeof(line) - n, ",%.2f", local.dsTemp[i]);
      else               n += snprintf(line + n, sizeof(line) - n, ",nan");
    }
    Serial.println(line);

#else
    // ---------- Format teks untuk debugging ----------
    Serial.println("------------------------------------------------");
    for (uint8_t i = 0; i < NUM_ANEMO; i++) {
      Serial.printf("ANEMO %-6s (GPIO%2u) | Raw: %6.1f | V_pin: %.3f V | V_sensor: %.3f V | %.1f m/s\n",
                    POS_LABEL[i], ANEMO_PINS[i], local.anemoRaw[i],
                    local.anemoPinV[i], local.anemoSensorV[i], local.windMs[i]);
    }
    for (uint8_t i = 0; i < NUM_DHT; i++) {
      if (local.dhtOk[i]) {
        Serial.printf("DHT   %-6s (GPIO%2u) | Suhu: %.1f C | Kelembapan: %.1f %%\n",
                      POS_LABEL[i], DHT_PINS[i], local.temp[i], local.hum[i]);
      } else {
        Serial.printf("DHT   %-6s (GPIO%2u) | Gagal membaca sensor\n", POS_LABEL[i], DHT_PINS[i]);
      }
    }
    if (local.pzemOk) {
      Serial.printf("PZEM | %.1f V | %.3f A | %.1f W | %.3f kWh | %.1f Hz | PF %.2f\n",
                    local.pzVoltage, local.pzCurrent, local.pzPower,
                    local.pzEnergy, local.pzFrequency, local.pzPf);
    } else {
      Serial.println("PZEM | Gagal membaca sensor");
    }
    for (uint8_t i = 0; i < NUM_DS; i++) {
      if (local.dsOk[i]) Serial.printf("DS%u  (GPIO %u) | Suhu: %.2f C\n", i + 1, ONEWIRE_PIN, local.dsTemp[i]);
      else               Serial.printf("DS%u  (GPIO %u) | Gagal membaca sensor\n", i + 1, ONEWIRE_PIN);
    }
#endif

    vTaskDelay(pdMS_TO_TICKS(SERIAL_INTERVAL));
  }
}

// ================== SETUP ==================
void setup() {
  Serial.begin(115200);
  delay(200);

  Wire.begin(21, 22);
  if (!display.begin(SSD1306_SWITCHCAPVCC, OLED_ADDR)) {
    Serial.println("#ERROR,OLED tidak terdeteksi");
    while (true) delay(1000);
  }

  bootAnimation();

  dataMutex = xSemaphoreCreateMutex();
  memset(&sensorData, 0, sizeof(sensorData));

  Serial.println("#INFO,Data Logger 4 Anemometer + 4 DHT22 + 4 DS18B20 + PZEM");
  printDsAddresses();

  //                       fungsi       nama       stack  param prio handle core
  xTaskCreatePinnedToCore(taskDHT,     "DHT",     4096,  NULL, 3,   NULL,  0);
  xTaskCreatePinnedToCore(taskDS,      "DS18B20", 4096,  NULL, 3,   NULL,  0);
  xTaskCreatePinnedToCore(taskPzem,    "PZEM",    4096,  NULL, 2,   NULL,  1);
  xTaskCreatePinnedToCore(taskAnemo,   "Anemo",   4096,  NULL, 2,   NULL,  1);
  xTaskCreatePinnedToCore(taskDisplay, "Display", 4096,  NULL, 1,   NULL,  1);
  xTaskCreatePinnedToCore(taskSerial,  "Serial",  4096,  NULL, 1,   NULL,  1);
}

void loop() {
  // Semua pekerjaan berjalan di task FreeRTOS
  vTaskDelete(NULL);
}