/*
 * POC - Monitor de espacos vazios em caixas | Firmware ESP32-CAM (AI-Thinker + OV2640 160°)
 *
 * Hardware: apenas o ESP32-CAM encaixado na placa ESP32-CAM-MB, alimentado pelo cabo USB.
 * Todo o controle e feito remotamente pela interface web do servidor Python.
 *
 * Fluxo: captura JPEG -> HTTP POST /api/upload -> resposta
 *        {"estado":"CPVC","alerta":1,"intervalo_ms":1000,"flash":0,"travar":1,"ae":0}
 *        -> aplica a configuracao recebida (intervalo, flash, trava de exposicao e ajuste de exposicao)
 *           e atualiza o LED de status.
 *
 * LED vermelho da placa (GPIO33, no verso do modulo):
 *   aceso fixo = existe pelo menos uma secao vazia | apagado = nenhuma secao vazia
 *   1 piscada  = Wi-Fi conectado | 3 piscadas = servidor inacessivel | 5 piscadas = erro na camera
 *
 * Arduino IDE: placa "AI Thinker ESP32-CAM", PSRAM habilitada. Nenhuma biblioteca extra.
 */
#include "esp_camera.h"
#include <WiFi.h>
#include <HTTPClient.h>
#include "secrets.h"

// ------------------------------------------------------------ configuracao
// rede e servidor ficam em secrets.h (copie secrets.example.h para secrets.h e preencha)
const char* WIFI_SSID  = WIFI_SSID_CFG;
const char* WIFI_SENHA = WIFI_SENHA_CFG;
const char* SERVIDOR   = SERVIDOR_CFG;

// valores iniciais; depois passam a ser controlados pela interface web
uint32_t intervaloMs = 1000;
bool usarFlash = false;
int travarExposicao = 0;   // 1 = congela exposicao, ganho e balanco de branco nos valores atuais
int ajusteExposicao = 0;   // -2 (mais escuro) a +2 (mais claro)

// ------------------------------------------------------------ pinos da placa
#define PIN_LED_STATUS 33   // LED vermelho (logica invertida: LOW = aceso)
#define PIN_FLASH       4   // LED flash branco

// ------------------------------------------------------------ pinos da camera (AI-Thinker)
#define PWDN_GPIO_NUM  32
#define RESET_GPIO_NUM -1
#define XCLK_GPIO_NUM   0
#define SIOD_GPIO_NUM  26
#define SIOC_GPIO_NUM  27
#define Y9_GPIO_NUM    35
#define Y8_GPIO_NUM    34
#define Y7_GPIO_NUM    39
#define Y6_GPIO_NUM    36
#define Y5_GPIO_NUM    21
#define Y4_GPIO_NUM    19
#define Y3_GPIO_NUM    18
#define Y2_GPIO_NUM     5
#define VSYNC_GPIO_NUM 25
#define HREF_GPIO_NUM  23
#define PCLK_GPIO_NUM  22

uint32_t ultimaFoto = 0;

// recuperacao automatica: mau contato no cabo da camera ou queda de tensao podem deixar o sensor
// gerando imagens corrompidas ate a placa reiniciar. Apos N falhas seguidas, reinicia sozinha.
#define LIMITE_FALHAS 5
int falhasSeguidas = 0;

// ------------------------------------------------------------ LED de status
void ledStatus(bool aceso) { digitalWrite(PIN_LED_STATUS, aceso ? LOW : HIGH); }

void piscar(int vezes, int ms) {
  for (int i = 0; i < vezes; i++) {
    ledStatus(true);  delay(ms);
    ledStatus(false); delay(ms);
  }
}

// le um numero inteiro do JSON de resposta, ex.: lerInt(r, "intervalo_ms", 1000)
long lerInt(const String& json, const char* chave, long padrao) {
  String busca = String("\"") + chave + "\":";
  int i = json.indexOf(busca);
  if (i < 0) return padrao;
  return json.substring(i + busca.length()).toInt();
}

// ------------------------------------------------------------ camera
// confere as marcas de inicio (FF D8) e fim (FF D9) de um JPEG; imagem cortada ou com lixo e descartada
bool jpegValido(const camera_fb_t* fb) {
  if (!fb || fb->len < 2000 || fb->buf[0] != 0xFF || fb->buf[1] != 0xD8) return false;
  for (size_t i = fb->len - 1; i > 0 && i > fb->len - 64; i--) {   // o fim pode ter bytes de preenchimento
    if (fb->buf[i - 1] == 0xFF && fb->buf[i] == 0xD9) return true;
  }
  return false;
}

void registrarFalha(const char* motivo) {
  falhasSeguidas++;
  Serial.printf("falha %d/%d: %s\n", falhasSeguidas, LIMITE_FALHAS, motivo);
  if (falhasSeguidas >= LIMITE_FALHAS) {
    Serial.println("camera instavel: reiniciando a placa");
    piscar(5, 80);
    ESP.restart();                         // mesmo efeito de regravar: reinicia e reconfigura a camera
  }
}

bool iniciarCamera() {
  camera_config_t c = {};
  c.ledc_channel = LEDC_CHANNEL_0;  c.ledc_timer = LEDC_TIMER_0;
  c.pin_d0 = Y2_GPIO_NUM; c.pin_d1 = Y3_GPIO_NUM; c.pin_d2 = Y4_GPIO_NUM; c.pin_d3 = Y5_GPIO_NUM;
  c.pin_d4 = Y6_GPIO_NUM; c.pin_d5 = Y7_GPIO_NUM; c.pin_d6 = Y8_GPIO_NUM; c.pin_d7 = Y9_GPIO_NUM;
  c.pin_xclk = XCLK_GPIO_NUM; c.pin_pclk = PCLK_GPIO_NUM;
  c.pin_vsync = VSYNC_GPIO_NUM; c.pin_href = HREF_GPIO_NUM;
  c.pin_sccb_sda = SIOD_GPIO_NUM; c.pin_sccb_scl = SIOC_GPIO_NUM;
  c.pin_pwdn = PWDN_GPIO_NUM; c.pin_reset = RESET_GPIO_NUM;
  c.xclk_freq_hz = 10000000;             // 10 MHz: mais tolerante ao cabo FPC longo (75 mm); 1 foto/s basta
  c.pixel_format = PIXFORMAT_JPEG;
  c.frame_size = FRAMESIZE_VGA;          // 640x480: suficiente para a analise por secao
  c.jpeg_quality = 12;
  c.fb_count = 2;
  c.fb_location = CAMERA_FB_IN_PSRAM;
  c.grab_mode = CAMERA_GRAB_LATEST;      // sempre a foto mais recente
  return esp_camera_init(&c) == ESP_OK;
}

// ------------------------------------------------------------ ajustes do sensor (controle remoto)
void aplicarSensor(int travar, int ae) {
  sensor_t* s = esp_camera_sensor_get();
  if (!s) return;
  ae = constrain(ae, -2, 2);
  if (ae != ajusteExposicao) {
    s->set_ae_level(s, ae);                 // so tem efeito com a exposicao automatica ligada
    ajusteExposicao = ae;
  }
  if (travar != travarExposicao) {
    // desligar o automatico congela os valores que o sensor estava usando
    s->set_exposure_ctrl(s, travar ? 0 : 1);
    s->set_gain_ctrl(s, travar ? 0 : 1);
    s->set_whitebal(s, travar ? 0 : 1);
    travarExposicao = travar;
    Serial.println(travar ? "exposicao travada" : "exposicao automatica");
  }
}

// ------------------------------------------------------------ envio da foto
void enviarFoto() {
  if (usarFlash) { digitalWrite(PIN_FLASH, HIGH); delay(150); }
  camera_fb_t* fb = esp_camera_fb_get();
  if (usarFlash) digitalWrite(PIN_FLASH, LOW);
  if (!fb) { registrarFalha("captura falhou"); return; }
  if (!jpegValido(fb)) {                   // nao envia lixo ao servidor
    esp_camera_fb_return(fb);
    registrarFalha("imagem corrompida");
    return;
  }

  HTTPClient http;
  http.begin(String(SERVIDOR) + "/api/upload");
  http.addHeader("Content-Type", "image/jpeg");
  http.setTimeout(5000);
  int status = http.POST(fb->buf, fb->len);
  esp_camera_fb_return(fb);

  if (status == 200) {
    String r = http.getString();
    ledStatus(lerInt(r, "alerta", 0) == 1);                       // aceso = ha secao vazia
    intervaloMs = max(300L, lerInt(r, "intervalo_ms", intervaloMs)); // controle remoto
    usarFlash = lerInt(r, "flash", usarFlash) == 1;
    aplicarSensor(lerInt(r, "travar", travarExposicao), lerInt(r, "ae", ajusteExposicao));
    Serial.println(r);
    falhasSeguidas = 0;
  } else if (status == 400) {
    registrarFalha("servidor recusou a imagem");   // JPEG passou na checagem, mas veio danificado
  } else {
    Serial.printf("erro HTTP %d\n", status);
    piscar(3, 100);                                               // servidor inacessivel
  }
  http.end();
}

// ------------------------------------------------------------ setup / loop
void setup() {
  Serial.begin(115200);
  pinMode(PIN_LED_STATUS, OUTPUT); ledStatus(false);
  pinMode(PIN_FLASH, OUTPUT);      digitalWrite(PIN_FLASH, LOW);

  if (!iniciarCamera()) {
    Serial.println("erro ao iniciar camera");
    piscar(5, 150);
    delay(2000); ESP.restart();
  }

  WiFi.begin(WIFI_SSID, WIFI_SENHA);
  uint32_t t0 = millis();
  while (WiFi.status() != WL_CONNECTED) {
    delay(300); Serial.print(".");
    if (millis() - t0 > 20000) { Serial.println("\nWi-Fi nao conectou: reiniciando"); ESP.restart(); }
  }
  Serial.printf("\nWi-Fi ok, IP: %s\n", WiFi.localIP().toString().c_str());
  piscar(1, 300);
}

void loop() {
  if (millis() - ultimaFoto >= intervaloMs) {
    ultimaFoto = millis();
    if (WiFi.status() == WL_CONNECTED) enviarFoto(); else WiFi.reconnect();
  }
}
