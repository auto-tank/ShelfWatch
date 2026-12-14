# ShelfWatch

Monitor de espaços vazios em prateleiras com visão computacional e IoT.

**Autores:** Italo Henrique Soares dos Santos, Lucas de Souza Bueno e Rodrigo Reis do Valle.
 
Um ESP32-CAM fotografa periodicamente uma caixa ou prateleira dividida em seções e envia as imagens por Wi-Fi para um servidor Python. O servidor calcula, com OpenCV, a porcentagem de ocupação de cada seção e a classifica como **vazia**, **parcial** ou **cheia**. O acompanhamento e o controle são feitos remotamente por uma interface web, e os alertas de seção vazia chegam pelo Telegram.

O projeto foi desenvolvido como prova de conceito na disciplina PISH II, com foco em baixo custo: o hardware é apenas o kit ESP32-CAM, sem componentes externos.

## Como funciona

1. O ESP32-CAM tira uma foto JPEG (640x480) no intervalo configurado e faz `POST /api/upload` para o servidor.
2. O servidor recorta a imagem nas seções cadastradas e calcula a ocupação de cada uma por um de dois métodos:
   - **Referência:** compara a foto atual com uma foto da caixa vazia, tirada na calibração.
   - **Cor do fundo:** mede quanto da cor do fundo da seção, por exemplo um papel colorido, ainda está visível.
3. Uma seção só muda de estado depois de 3 leituras iguais seguidas, o que evita oscilações.
4. A resposta ao ESP32-CAM traz o estado das seções e a configuração da câmera (intervalo, flash e exposição), que ele aplica na próxima foto.
5. A interface web mostra a imagem anotada, a ocupação de cada seção e o histórico de mudanças.
6. O bot do Telegram envia alertas e responde a comandos.

## O que o projeto integra

| Parte | Descrição |
|---|---|
| Firmware (`firmware/`) | Captura e envio das fotos, validação do JPEG, reinício automático em caso de falha da câmera, LED de status e aplicação da configuração remota. |
| Servidor (`servidor/app.py`) | API Flask, processamento de imagem com OpenCV, cadastro de seções, histórico em CSV e alertas. |
| Interface web (`servidor/templates/`) | Painel em Bootstrap com a imagem ao vivo, o gerenciamento de seções (desenhar, gerar grade, renomear e remover), a calibração, o controle da câmera e o card do Telegram. |
| Bot do Telegram (`servidor/telegram_bot.py`) | Envio de status e alertas com a foto anotada e os comandos `/status`, `/foto`, `/start` e `/parar`. Funciona localmente, sem IP público. |

### Alertas do Telegram

| Situação | Quando dispara |
|---|---|
| Seção vazia | A seção fica vazia por mais tempo que o configurado no painel. O aviso se repete no mesmo intervalo enquanto ela continuar vazia. |
| Seção reposta | Uma seção que gerou alerta volta a ter produto. |
| Câmera offline | O ESP32-CAM fica sem enviar fotos pelo tempo configurado. |
| Câmera de volta | O ESP32-CAM volta a enviar fotos depois de um alerta de offline. |

## Estrutura do repositório

```
firmware/esp32cam_monitor/
  esp32cam_monitor.ino     firmware do ESP32-CAM
  secrets.example.h        modelo com os dados da rede Wi-Fi e o endereço do servidor
servidor/
  app.py                   servidor Flask + visão computacional + alertas
  telegram_bot.py          cliente da API de bots do Telegram
  templates/index.html     interface web
  requirements.txt         dependências Python
  .env.example             modelo de configuração do Telegram
```

Arquivos gerados durante o uso (`config.json`, `referencia.png`, `historico.csv`) e arquivos com segredos (`.env`, `secrets.h`) ficam fora do Git.

## Requisitos mínimos

### Hardware

- Módulo ESP32-CAM (AI-Thinker) com câmera OV2640
- Placa base ESP32-CAM-MB (USB-serial CH340), usada para gravar e alimentar o módulo
- Cabo micro-USB com dados
- Fonte USB 5 V / 2 A. A porta USB do notebook pode não fornecer corrente suficiente durante a transmissão Wi-Fi.
- Antena externa 2,4 GHz (opcional)

### Software

- Python 3.10 ou superior (desenvolvido e testado com 3.12)
- Arduino IDE 2.x com o pacote de placas **esp32** da Espressif
- Rede Wi-Fi de 2,4 GHz, com o ESP32-CAM e o computador do servidor conectados à mesma rede
- Conta no Telegram (opcional, apenas para os alertas)

## Como executar

### 1. Servidor

```bash
git clone https://github.com/auto-tank/ShelfWatch.git
cd ShelfWatch/servidor

python -m venv .venv
# Windows
.venv\Scripts\activate
# Linux / macOS
source .venv/bin/activate

pip install -r requirements.txt
python app.py
```

Abra `http://localhost:5000` no navegador. Para acessar o painel de outro dispositivo da rede, use `http://<IP-do-computador>:5000`.

Descubra o IP do computador com `ipconfig` (Windows) ou `ip addr` (Linux). Ele será usado no firmware. No Windows, na primeira execução, permita o acesso do Python à rede quando o firewall perguntar.

### 2. Firmware

1. Na pasta `firmware/esp32cam_monitor/`, copie `secrets.example.h` para `secrets.h` e preencha:

   ```c
   #define WIFI_SSID_CFG   "NOME_DA_REDE"
   #define WIFI_SENHA_CFG  "SENHA_DA_REDE"
   #define SERVIDOR_CFG    "http://192.168.0.10:5000"   // IP do computador com o servidor
   ```

2. Abra `esp32cam_monitor.ino` na Arduino IDE.
3. Em **Ferramentas**, selecione a placa **AI Thinker ESP32-CAM** e confirme que a PSRAM está habilitada.
4. Encaixe o ESP32-CAM na placa ESP32-CAM-MB, conecte o USB, escolha a porta e clique em **Carregar**. Se a gravação não iniciar, segure o botão **IO0**, pressione e solte **RST**, solte **IO0** e tente de novo.
5. Abra o Monitor Serial (115200 baud) para acompanhar a conexão e as respostas do servidor.

O LED vermelho da placa indica o estado:

| LED | Significado |
|---|---|
| Aceso fixo | Existe pelo menos uma seção vazia |
| 1 piscada | Wi-Fi conectado |
| 3 piscadas | Servidor inacessível |
| 5 piscadas | Erro na câmera. A placa reinicia sozinha. |

### 3. Primeiro uso

1. Posicione a câmera acima da caixa, olhando para baixo, e confira a imagem no painel.
2. Crie as seções com **Nova seção**, arrastando sobre a imagem, ou com **Gerar grade**, por exemplo `2x3`.
3. Com a caixa vazia, ajuste a exposição se a imagem estiver clara demais e clique em **Calibrar (caixa vazia)**. A exposição da câmera é travada automaticamente.
4. Coloque os produtos e ajuste a sensibilidade e os limites de vazio e cheio, se necessário.

Como alternativa à calibração, forre o fundo das seções com papel de cor forte e use **Usar cor do fundo**, clicando sobre o papel.

### 4. Telegram (opcional)

1. No Telegram, converse com o **@BotFather**, envie `/newbot` e copie o token gerado.
2. Em `servidor/`, copie `.env.example` para `.env` e preencha:

   ```
   TELEGRAM_TOKEN=123456:ABC...
   TELEGRAM_CHATS_PERMITIDOS=
   ```

   `TELEGRAM_CHATS_PERMITIDOS` é opcional: com os IDs dos chats separados por vírgula, só esses chats conseguem se vincular. Quando um chat não autorizado envia `/start`, o bot responde com o ID dele.
3. Reinicie o servidor e envie `/start` para o seu bot.
4. No card **Telegram** do painel, defina os tempos de alerta. O botão **Enviar status agora** envia a situação atual de todas as seções com a foto.

| Comando | Função |
|---|---|
| `/status` | Estado e ocupação de cada seção |
| `/foto` | Imagem atual anotada com as seções |
| `/start` | Vincula o chat aos alertas |
| `/parar` | Desvincula o chat |

## API

| Método e rota | Uso |
|---|---|
| `POST /api/upload` | Recebe o JPEG do ESP32-CAM. Resposta: `{"estado":"CPVC","alerta":1,"intervalo_ms":1000,"flash":0,"travar":1,"ae":0}`, com uma letra por seção (C cheia, P parcial, V vazia, `-` sem leitura). |
| `POST /api/calibrar` | Salva a imagem atual como referência da caixa vazia. |
| `GET/POST /api/secoes` | Lê ou salva as seções. |
| `POST /api/config` | Altera fonte, método, limites, intervalo, flash e exposição. |
| `GET /api/estado` | Estado das seções, histórico, configuração e estado do Telegram. |
| `GET /stream` | Vídeo MJPEG com as seções anotadas. |
| `POST /api/telegram/config` | Ativa ou desativa os alertas e define os tempos. |
| `POST /api/telegram/status` | Envia o status atual para os chats vinculados. |

## Problemas comuns

- **`POST /api/upload` com erro 400 e o painel mostrando "imagem corrompida":** mau contato no cabo da câmera ou queda de tensão. Encaixe a fita da câmera até o fim, feche a trava do conector e use uma fonte de 5 V / 2 A. Depois de 5 falhas seguidas, o firmware reinicia a placa sozinho.
- **A placa reinicia em ciclo ou faz um chiado:** alimentação insuficiente (*brownout*). Troque o cabo USB por um mais curto e use outra fonte.
- **O ESP32-CAM não conecta:** confira se a rede é de 2,4 GHz e se o IP em `SERVIDOR_CFG` é o do computador onde o servidor está rodando.
- **Detecção fraca com objetos claros:** a imagem da referência está clara demais. Destrave a exposição, escolha -1 ou -2 em "Ajuste de exposição", espere a imagem estabilizar e calibre de novo.
