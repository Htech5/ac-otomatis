/*
  ARDUINO UNO - 5x SHT21 via TCA9548A + Anemometer + OLED
  --------------------------------------------------------
  - TCA9548A I2C Multiplexer di alamat 0x70
  - 5x SHT21 (suhu & kelembapan) di channel 0,1,2,3,4 TCA9548A
  - Anemometer analog (kecepatan angin) di A0
  - Wind vane / arah angin analog di A1
  - OLED SSD1306 128x64 I2C di alamat 0x3C (langsung ke SDA/SCL Uno)

  Library yang dibutuhkan (install lewat Library Manager):
  - Adafruit SHT31 Library  --> TIDAK dipakai, kita pakai library khusus SHT21:
    "Sodaq_SHT2x" atau "SHT2x" (pilih salah satu yang tersedia)
  - Adafruit GFX Library
  - Adafruit SSD1306

  Catatan penting:
  SHT21 tidak punya pin alamat yang bisa diubah (fixed di 0x40),
  makanya WAJIB pakai TCA9548A supaya bisa baca 5 sensor sekaligus.
*/

#include <Wire.h>
#include <Adafruit_GFX.h>
#include <Adafruit_SSD1306.h>

// ---------------- KONFIGURASI ----------------
#define TCA9548A_ADDR   0x70   // alamat I2C default TCA9548A
#define SHT21_ADDR      0x40   // alamat I2C default SHT21

#define OLED_WIDTH      128
#define OLED_HEIGHT     64
#define OLED_RESET      -1
#define OLED_ADDR       0x3C

#define JUMLAH_SHT21    5      // channel 0 - 4

#define PIN_ANEMOMETER  A0     // kecepatan angin
#define PIN_WINDVANE    A1     // arah angin (opsional)

// Kalibrasi anemometer (SESUAIKAN dengan datasheet anemometer Anda)
// Contoh umum: output 0.4V - 2.0V => 0 - 32.4 m/s (tipe kupu-kupu Wind Speed Sensor)
#define ANEMOMETER_V_MIN   0.4
#define ANEMOMETER_V_MAX   2.0
#define ANEMOMETER_SPD_MIN 0.0
#define ANEMOMETER_SPD_MAX 32.4

Adafruit_SSD1306 display(OLED_WIDTH, OLED_HEIGHT, &Wire, OLED_RESET);

float suhu[JUMLAH_SHT21];
float rh[JUMLAH_SHT21];
bool  sensorOK[JUMLAH_SHT21];

int halamanTampil = 0;         // untuk bergantian tampilan tiap channel
unsigned long waktuGantiHalaman = 0;
const unsigned long INTERVAL_GANTI = 2000; // ganti tampilan tiap 2 detik

// ---------------- FUNGSI TCA9548A ----------------
void tcaSelect(uint8_t channel) {
  if (channel > 7) return;
  Wire.beginTransmission(TCA9548A_ADDR);
  Wire.write(1 << channel);
  Wire.endTransmission();
}

// ---------------- FUNGSI SHT21 (manual, tanpa library khusus) ----------------
// Perintah SHT21 (No Hold Master Mode)
#define SHT21_CMD_TEMP  0xF3
#define SHT21_CMD_RH    0xF5

bool sht21Read(float &temperature, float &humidity) {
  uint16_t rawT, rawRH;

  // ---- Baca Suhu ----
  Wire.beginTransmission(SHT21_ADDR);
  Wire.write(SHT21_CMD_TEMP);
  if (Wire.endTransmission() != 0) return false;

  delay(85); // waktu konversi suhu max ~85ms (resolusi 14 bit)

  Wire.requestFrom(SHT21_ADDR, 3);
  if (Wire.available() < 3) return false;
  rawT = Wire.read() << 8;
  rawT |= Wire.read();
  rawT &= 0xFFFC; // buang 2 bit status
  Wire.read(); // checksum, diabaikan (bisa ditambah validasi jika perlu)

  temperature = -46.85 + 175.72 * ((float)rawT / 65536.0);

  // ---- Baca Kelembapan ----
  Wire.beginTransmission(SHT21_ADDR);
  Wire.write(SHT21_CMD_RH);
  if (Wire.endTransmission() != 0) return false;

  delay(29); // waktu konversi RH max ~29ms (resolusi 12 bit)

  Wire.requestFrom(SHT21_ADDR, 3);
  if (Wire.available() < 3) return false;
  rawRH = Wire.read() << 8;
  rawRH |= Wire.read();
  rawRH &= 0xFFFC;
  Wire.read(); // checksum

  humidity = -6.0 + 125.0 * ((float)rawRH / 65536.0);

  return true;
}

// ---------------- FUNGSI ANEMOMETER ----------------
float bacaKecepatanAngin() {
  int adc = analogRead(PIN_ANEMOMETER);
  float voltage = adc * (5.0 / 1023.0);

  if (voltage <= ANEMOMETER_V_MIN) return 0.0;

  float speed = (voltage - ANEMOMETER_V_MIN) *
                (ANEMOMETER_SPD_MAX - ANEMOMETER_SPD_MIN) /
                (ANEMOMETER_V_MAX - ANEMOMETER_V_MIN);

  if (speed < 0) speed = 0;
  return speed;
}

float bacaArahAngin() {
  // Placeholder sederhana: mengembalikan tegangan wind vane
  // Sesuaikan dengan tabel resistansi wind vane Anda jika perlu arah mata angin
  int adc = analogRead(PIN_WINDVANE);
  float voltage = adc * (5.0 / 1023.0);
  return voltage;
}

// ---------------- SETUP ----------------
void setup() {
  Serial.begin(9600);
  Wire.begin();

  // Inisialisasi OLED
  if (!display.begin(SSD1306_SWITCHCAPVCC, OLED_ADDR)) {
    Serial.println(F("OLED gagal diinisialisasi!"));
    while (1);
  }
  display.clearDisplay();
  display.setTextSize(1);
  display.setTextColor(SSD1306_WHITE);
  display.setCursor(0, 0);
  display.println(F("Inisialisasi..."));
  display.display();

  delay(1000);
}

// ---------------- LOOP ----------------
void loop() {
  // Baca semua SHT21 lewat TCA9548A channel 0-4
  for (int ch = 0; ch < JUMLAH_SHT21; ch++) {
    tcaSelect(ch);
    delay(10);
    sensorOK[ch] = sht21Read(suhu[ch], rh[ch]);
  }

  // Baca anemometer & wind vane (langsung dari pin analog, tidak lewat mux)
  float windSpeed = bacaKecepatanAngin();
  float windDir   = bacaArahAngin();

  // Cetak ke Serial Monitor untuk debugging
  Serial.println(F("=================================="));
  for (int ch = 0; ch < JUMLAH_SHT21; ch++) {
    Serial.print(F("CH")); Serial.print(ch); Serial.print(F(": "));
    if (sensorOK[ch]) {
      Serial.print(F("Suhu=")); Serial.print(suhu[ch], 1);
      Serial.print(F("C  RH=")); Serial.print(rh[ch], 1);
      Serial.println(F("%"));
    } else {
      Serial.println(F("Sensor tidak terbaca"));
    }
  }
  Serial.print(F("Wind Speed: ")); Serial.print(windSpeed, 2); Serial.println(F(" m/s"));
  Serial.print(F("Wind Vane V: ")); Serial.println(windDir, 2);

  // Tampilkan bergantian ke OLED
  if (millis() - waktuGantiHalaman > INTERVAL_GANTI) {
    waktuGantiHalaman = millis();
    halamanTampil++;
    if (halamanTampil > JUMLAH_SHT21) halamanTampil = 0; // 0..4 = sensor, 5 = anemometer
  }

  display.clearDisplay();
  display.setCursor(0, 0);

  if (halamanTampil < JUMLAH_SHT21) {
    int ch = halamanTampil;
    display.setTextSize(1);
    display.print(F("SHT21 - Channel "));
    display.println(ch);
    display.drawLine(0, 10, 128, 10, SSD1306_WHITE);

    display.setTextSize(2);
    display.setCursor(0, 20);
    if (sensorOK[ch]) {
      display.print(suhu[ch], 1);
      display.println(F(" C"));
      display.print(rh[ch], 1);
      display.println(F(" %"));
    } else {
      display.setTextSize(1);
      display.println(F("Sensor Error"));
    }
  } else {
    display.setTextSize(1);
    display.println(F("ANEMOMETER"));
    display.drawLine(0, 10, 128, 10, SSD1306_WHITE);

    display.setTextSize(2);
    display.setCursor(0, 20);
    display.print(windSpeed, 2);
    display.println(F(" m/s"));

    display.setTextSize(1);
    display.setCursor(0, 45);
    display.print(F("Vane: "));
    display.print(windDir, 2);
    display.println(F(" V"));
  }

  display.display();

  delay(500);
}