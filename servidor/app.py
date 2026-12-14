"""
POC - Monitor de espacos vazios em caixas (visao computacional + IoT)

Servidor Flask que:
  * obtem imagens da caixa (webcam local, ESP32-CAM via HTTP ou upload do ESP32);
  * divide a imagem em SECOES configuraveis pela GUI web;
  * calcula a % de ocupacao de cada secao (OpenCV) e classifica em vazio/parcial/cheio;
  * registra historico de mudancas;
  * controla o ESP32-CAM remotamente: a resposta de cada foto leva o intervalo de captura e o flash;
  * envia status e alertas pelo Telegram e responde aos comandos /status e /foto.

Executar:  python app.py      ->  abrir http://localhost:5000
Telegram:  copie .env.example para .env e preencha TELEGRAM_TOKEN (opcional).
"""
import csv
import html
import json
import os
import threading
import time
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np
import requests
from flask import Flask, Response, jsonify, render_template, request

from telegram_bot import Telegram, TelegramErro

BASE = Path(__file__).parent
CONFIG_PATH = BASE / "config.json"
REF_PATH = BASE / "referencia.png"
HIST_PATH = BASE / "historico.csv"
ENV_PATH = BASE / ".env"


def carregar_env(caminho):
    """Le um .env simples (CHAVE=valor) sem dependencias extras. Variaveis ja definidas tem prioridade."""
    if not caminho.exists():
        return
    for linha in caminho.read_text(encoding="utf-8").splitlines():
        linha = linha.strip()
        if linha and not linha.startswith("#") and "=" in linha:
            chave, valor = linha.split("=", 1)
            os.environ.setdefault(chave.strip(), valor.strip().strip('"').strip("'"))


carregar_env(ENV_PATH)

CONFIG_PADRAO = {
    # "upload" = ESP32-CAM envia as fotos (padrao) | "http://<ip>/capture" = servidor busca no ESP32-CAM
    # "0" = webcam do notebook (plano B) | caminho de um arquivo de imagem (testes)
    "fonte": "upload",
    "intervalo_s": 1.0,        # periodo entre capturas (ESP32-CAM e webcam)
    "flash": False,            # liga o LED flash do ESP32-CAM no momento da foto
    "travar_exposicao": False, # congela exposicao, ganho e balanco de branco (ligado ao calibrar)
    "ajuste_exposicao": 0,     # compensacao de exposicao do sensor: -2 (mais escuro) a +2 (mais claro)
    "modo": "referencia",      # "referencia" (compara com a caixa vazia) ou "cor" (cor do fundo)
    "sensibilidade": 35,       # diferenca minima de cor p/ considerar pixel ocupado (modo referencia)
    "limiar_vazio": 5,         # ocupacao < 5%   -> vazio (qualquer produto na secao ja tira do "vazio")
    "limiar_cheio": 60,        # ocupacao >= 60% -> cheio (entre os dois -> parcial)
    "cor_hsv": None,           # [h, s, v] do fundo das secoes (modo cor)
    "telegram_ativo": True,    # alertas automaticos pelo Telegram
    "alerta_vazio_min": 5,     # avisa (e repete a cada N min) quando uma secao fica vazia por N min
    "offline_min": 2,          # avisa quando a camera fica N min sem enviar fotos
    "telegram_chats": [],      # chats vinculados com /start: [{"id": 123, "nome": "..."}]
    "secoes": [
        {"nome": "A1", "x": 0.05, "y": 0.05, "w": 0.43, "h": 0.43},
        {"nome": "A2", "x": 0.52, "y": 0.05, "w": 0.43, "h": 0.43},
        {"nome": "B1", "x": 0.05, "y": 0.52, "w": 0.43, "h": 0.43},
        {"nome": "B2", "x": 0.52, "y": 0.52, "w": 0.43, "h": 0.43},
    ],
}

CORES_ESTADO = {"vazio": (60, 60, 230), "parcial": (40, 200, 240), "cheio": (80, 190, 80), None: (160, 160, 160)}
CODIGO_ESTADO = {"vazio": "V", "parcial": "P", "cheio": "C"}
ESTABILIDADE = 3  # nº de leituras iguais seguidas para confirmar mudanca de estado

app = Flask(__name__)
lock = threading.Lock()


def carregar_config():
    if CONFIG_PATH.exists():
        cfg = dict(CONFIG_PADRAO)
        cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
        return cfg
    return json.loads(json.dumps(CONFIG_PADRAO))


def salvar_config():
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")


cfg = carregar_config()
referencia = cv2.imread(str(REF_PATH)) if REF_PATH.exists() else None
ultimo_frame = None          # imagem crua mais recente
ultimo_anotado = None        # JPEG anotado mais recente
resultado = {"secoes": [], "atualizado": None, "erro": None}
estados_confirmados = {}     # indice da secao -> estado confirmado
candidatos = {}              # indice da secao -> (estado, contagem)
historico = []               # ultimas mudancas (mais recente primeiro)
desde = {}                   # indice da secao -> instante (time.time) em que entrou no estado atual
ultima_foto_ts = None        # instante da ultima imagem processada (para detectar camera offline)

# Telegram
bot = None                   # instancia de Telegram (None = token nao configurado)
tg = {"bot": None, "erro": None}
ultimo_alerta = {}           # indice da secao -> instante do ultimo alerta de "vazia"
alertadas = set()            # secoes com alerta de "vazia" enviado (para avisar quando forem repostas)
eventos = []                 # fila de avisos gerados na analise: ("reposta", nome, estado) | ("online", None, None)
offline_alertado = False


def reiniciar_estados():
    for d in (estados_confirmados, candidatos, desde, ultimo_alerta):
        d.clear()
    alertadas.clear()


# ----------------------------------------------------------------------------- visao computacional
def mascara_ocupacao(frame):
    """Retorna mascara binaria (255 = ocupado) ou None se o modo ainda nao foi calibrado."""
    h, w = frame.shape[:2]
    if cfg["modo"] == "referencia":
        if referencia is None:
            return None
        ref = cv2.resize(referencia, (w, h))
        a = cv2.GaussianBlur(cv2.cvtColor(frame, cv2.COLOR_BGR2LAB), (9, 9), 0).astype(np.int16)
        b = cv2.GaussianBlur(cv2.cvtColor(ref, cv2.COLOR_BGR2LAB), (9, 9), 0).astype(np.int16)
        d = np.abs(a - b)
        # luminancia pesa menos para tolerar pequenas variacoes de iluminacao/sombra
        dist = 0.5 * d[..., 0] + d[..., 1] + d[..., 2]
        mask = (dist > cfg["sensibilidade"]).astype(np.uint8) * 255
    else:
        if not cfg.get("cor_hsv"):
            return None
        hsv = cv2.cvtColor(cv2.GaussianBlur(frame, (7, 7), 0), cv2.COLOR_BGR2HSV)
        hh, ss, vv = cfg["cor_hsv"]
        lo_s, hi_s = max(ss - 70, 0), min(ss + 70, 255)
        lo_v, hi_v = max(vv - 80, 0), min(vv + 80, 255)
        lo_h, hi_h = hh - 12, hh + 12
        fundo = cv2.inRange(hsv, (max(lo_h, 0), lo_s, lo_v), (min(hi_h, 179), hi_s, hi_v))
        if lo_h < 0:   # matiz "da a volta" (vermelho)
            fundo |= cv2.inRange(hsv, (180 + lo_h, lo_s, lo_v), (179, hi_s, hi_v))
        if hi_h > 179:
            fundo |= cv2.inRange(hsv, (0, lo_s, lo_v), (hi_h - 180, hi_s, hi_v))
        mask = cv2.bitwise_not(fundo)  # o que NAO e fundo esta ocupando espaco
    kernel = np.ones((5, 5), np.uint8)
    return cv2.morphologyEx(mask, cv2.MORPH_OPEN, kernel)


def classificar(ocupacao):
    if ocupacao is None:
        return None
    if ocupacao < cfg["limiar_vazio"]:
        return "vazio"
    if ocupacao >= cfg["limiar_cheio"]:
        return "cheio"
    return "parcial"


def registrar_mudanca(nome, de, para):
    evento = {"hora": datetime.now().strftime("%d/%m %H:%M:%S"), "secao": nome, "de": de or "-", "para": para}
    historico.insert(0, evento)
    del historico[200:]
    novo = not HIST_PATH.exists()
    with HIST_PATH.open("a", newline="", encoding="utf-8") as f:
        wr = csv.DictWriter(f, fieldnames=list(evento))
        if novo:
            wr.writeheader()
        wr.writerow(evento)


def processar(frame):
    global ultimo_anotado, ultima_foto_ts, offline_alertado
    if offline_alertado:
        offline_alertado = False
        eventos.append(("online", None, None))
    h, w = frame.shape[:2]
    mask = mascara_ocupacao(frame)
    overlay = frame.copy()
    secoes = []
    for i, s in enumerate(cfg["secoes"]):
        x0, y0 = int(s["x"] * w), int(s["y"] * h)
        x1, y1 = int((s["x"] + s["w"]) * w), int((s["y"] + s["h"]) * h)
        occ = None
        if mask is not None and x1 > x0 and y1 > y0:
            occ = round(float(mask[y0:y1, x0:x1].mean()) / 255 * 100, 1)
        lido = classificar(occ)

        # filtro de estabilidade: so muda o estado confirmado apos N leituras iguais
        atual = estados_confirmados.get(i)   # por indice: nomes repetidos nao se misturam
        cand, n = candidatos.get(i, (None, 0))
        n = n + 1 if lido == cand else 1
        candidatos[i] = (lido, n)
        if lido != atual and n >= ESTABILIDADE:
            if lido is not None:
                registrar_mudanca(s["nome"], atual, lido)
            if atual == "vazio" and lido in ("parcial", "cheio") and i in alertadas:
                alertadas.discard(i)
                ultimo_alerta.pop(i, None)
                eventos.append(("reposta", s["nome"], lido))
            estados_confirmados[i] = atual = lido
            desde[i] = time.time()

        cor = CORES_ESTADO[atual]
        cv2.rectangle(overlay, (x0, y0), (x1, y1), cor, -1)
        cv2.rectangle(frame, (x0, y0), (x1, y1), cor, 3)
        texto = f"{s['nome']}: {occ:.0f}%" if occ is not None else f"{s['nome']}: calibrar"
        cv2.putText(frame, texto, (x0 + 6, y0 + 26), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 0, 0), 4)
        cv2.putText(frame, texto, (x0 + 6, y0 + 26), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (255, 255, 255), 2)
        secoes.append({"nome": s["nome"], "ocupacao": occ, "estado": atual})

    anotado = cv2.addWeighted(overlay, 0.25, frame, 0.75, 0)
    ok, jpg = cv2.imencode(".jpg", anotado, [cv2.IMWRITE_JPEG_QUALITY, 80])
    with lock:
        ultimo_anotado = jpg.tobytes() if ok else ultimo_anotado
        ultima_foto_ts = time.time()
        resultado.update(secoes=secoes, atualizado=datetime.now().strftime("%H:%M:%S"), erro=None)
    return secoes


# ----------------------------------------------------------------------------- captura
def loop_captura():
    global ultimo_frame
    cap, fonte_aberta = None, None
    while True:
        fonte = str(cfg["fonte"]).strip()
        try:
            frame = None
            if fonte != fonte_aberta and cap is not None:
                cap.release()
                cap = None
            if fonte == "upload":
                time.sleep(0.5)
                continue
            if fonte.startswith("http"):
                r = requests.get(fonte, timeout=5)
                frame = cv2.imdecode(np.frombuffer(r.content, np.uint8), cv2.IMREAD_COLOR)
            elif fonte.isdigit():
                if cap is None:
                    cap = cv2.VideoCapture(int(fonte), cv2.CAP_DSHOW)
                    fonte_aberta = fonte
                ok, frame = cap.read()
                if not ok:
                    raise RuntimeError("webcam nao respondeu")
            else:
                frame = cv2.imread(fonte)
            if frame is None:
                raise RuntimeError(f"sem imagem da fonte '{fonte}'")
            with lock:
                ultimo_frame = frame.copy()
            processar(frame)
        except Exception as e:  # mantem o servidor vivo mesmo com a fonte fora do ar
            with lock:
                resultado["erro"] = str(e)
            time.sleep(1)
        time.sleep(cfg["intervalo_s"])


# ----------------------------------------------------------------------------- rotas
@app.get("/")
def index():
    return render_template("index.html")


@app.get("/stream")
def stream():
    def gerar():
        while True:
            with lock:
                jpg = ultimo_anotado
            if jpg:
                yield b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + jpg + b"\r\n"
            time.sleep(0.3)
    return Response(gerar(), mimetype="multipart/x-mixed-replace; boundary=frame")


@app.get("/api/estado")
def api_estado():
    with lock:
        return jsonify(
            **resultado, historico=historico[:30],
            config={k: v for k, v in cfg.items() if k not in ("secoes", "telegram_chats")},
            telegram=info_telegram(),
            calibrado=(referencia is not None) if cfg["modo"] == "referencia" else bool(cfg.get("cor_hsv")),
        )


@app.route("/api/secoes", methods=["GET", "POST"])
def api_secoes():
    if request.method == "POST":
        secoes = request.get_json()
        cfg["secoes"] = [
            {"nome": str(s["nome"])[:20], **{k: min(max(float(s[k]), 0.0), 1.0) for k in ("x", "y", "w", "h")}}
            for s in secoes
        ]
        reiniciar_estados()
        salvar_config()
    return jsonify(cfg["secoes"])


@app.post("/api/config")
def api_config():
    dados = request.get_json()
    antes = {k: cfg.get(k) for k in ("fonte", "modo", "sensibilidade", "limiar_vazio", "limiar_cheio")}
    for k in ("fonte", "modo"):
        if k in dados:
            cfg[k] = str(dados[k])
    for k in ("flash", "travar_exposicao"):
        if k in dados:
            cfg[k] = bool(dados[k])
    if "ajuste_exposicao" in dados:
        cfg["ajuste_exposicao"] = min(max(int(float(dados["ajuste_exposicao"])), -2), 2)
    for k in ("sensibilidade", "limiar_vazio", "limiar_cheio", "intervalo_s"):
        if k in dados:
            cfg[k] = float(dados[k])
    if any(cfg.get(k) != v for k, v in antes.items()):
        reiniciar_estados()   # mudou a analise: estados e cronometros recomecam
    salvar_config()
    return jsonify(ok=True)


@app.post("/api/calibrar")
def api_calibrar():
    """Guarda a imagem atual como referencia da caixa VAZIA."""
    global referencia
    with lock:
        if ultimo_frame is None:
            return jsonify(ok=False, erro="nenhuma imagem recebida ainda"), 400
        referencia = ultimo_frame.copy()
    cv2.imwrite(str(REF_PATH), referencia)
    # congela a exposicao no valor atual: as proximas fotos ficam comparaveis com a referencia
    cfg["travar_exposicao"] = True
    salvar_config()
    return jsonify(ok=True)


@app.post("/api/cor")
def api_cor():
    """Amostra a cor do fundo da secao no ponto clicado (x, y normalizados)."""
    p = request.get_json()
    with lock:
        if ultimo_frame is None:
            return jsonify(ok=False, erro="nenhuma imagem recebida ainda"), 400
        frame = ultimo_frame.copy()
    h, w = frame.shape[:2]
    cx, cy = int(float(p["x"]) * w), int(float(p["y"]) * h)
    patch = frame[max(cy - 8, 0):cy + 8, max(cx - 8, 0):cx + 8]
    hsv = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV).reshape(-1, 3)
    cfg["cor_hsv"] = [int(v) for v in np.median(hsv, axis=0)]
    cfg["modo"] = "cor"
    salvar_config()
    return jsonify(ok=True, cor_hsv=cfg["cor_hsv"])


@app.post("/api/upload")
def api_upload():
    """Endpoint do ESP32-CAM: recebe o JPEG e responde o estado das secoes + configuracao remota.

    Ex.: {"estado":"CPVC","alerta":1,"intervalo_ms":1000,"flash":0,"travar":1,"ae":-1}
    estado: 1 letra por secao (C = cheia, P = parcial, V = vazia, - = sem leitura)
    """
    global ultimo_frame
    frame = cv2.imdecode(np.frombuffer(request.get_data(), np.uint8), cv2.IMREAD_COLOR)
    if frame is None:
        # quase sempre mau contato no cabo da camera ou queda de tensao no ESP32-CAM
        with lock:
            resultado["erro"] = "imagem corrompida recebida do ESP32-CAM (verifique o cabo da câmera e o USB)"
        return jsonify(erro="imagem invalida"), 400
    with lock:
        ultimo_frame = frame.copy()
    secoes = processar(frame)
    estado = "".join(CODIGO_ESTADO.get(s["estado"], "-") for s in secoes)
    return jsonify(estado=estado, alerta=int("V" in estado),
                   intervalo_ms=max(int(cfg["intervalo_s"] * 1000), 300), flash=int(cfg["flash"]),
                   travar=int(cfg["travar_exposicao"]), ae=int(cfg["ajuste_exposicao"]))


# ----------------------------------------------------------------------------- Telegram
COMANDOS = [("status", "Situação atual das seções"), ("foto", "Imagem atual com as seções"),
            ("start", "Vincular este chat aos alertas"), ("parar", "Parar de receber alertas")]


def duracao(segundos):
    m = int(segundos // 60)
    if m < 1:
        return "menos de 1 min"
    if m < 60:
        return f"{m} min"
    return f"{m // 60} h {m % 60:02d} min"


def chats_permitidos():
    """Se TELEGRAM_CHATS_PERMITIDOS estiver no .env, so esses chats podem se vincular."""
    ids = os.environ.get("TELEGRAM_CHATS_PERMITIDOS", "").replace(" ", "")
    return {int(x) for x in ids.split(",") if x.lstrip("-").isdigit()}


def info_telegram():
    return {"configurado": bot is not None, "bot": tg["bot"], "erro": tg["erro"],
            "chats": [c["nome"] for c in cfg["telegram_chats"]]}


def texto_status():
    agora = time.time()
    with lock:
        secoes = list(resultado["secoes"])
    linhas = [f"<b>Status das seções</b> ({datetime.now().strftime('%d/%m %H:%M')})"]
    for i, s in enumerate(secoes):
        occ = "-" if s["ocupacao"] is None else f"{s['ocupacao']:.0f}%"
        estado = (s["estado"] or "sem leitura").upper()
        tempo = f" há {duracao(agora - desde[i])}" if s["estado"] and i in desde else ""
        linhas.append(f"{html.escape(s['nome'])}: <b>{estado}</b> ({occ}){tempo}")
    if not secoes:
        linhas.append("Nenhuma leitura ainda.")
    if ultima_foto_ts is None:
        linhas.append("\nA câmera ainda não enviou nenhuma foto.")
    elif agora - ultima_foto_ts > 60:
        linhas.append(f"\nÚltima foto recebida há {duracao(agora - ultima_foto_ts)}.")
    return "\n".join(linhas)


def enviar(chat_id, texto, foto=False):
    with lock:
        jpg = ultimo_anotado
    if foto and jpg and len(texto) <= 1000:
        bot.enviar_foto(chat_id, jpg, texto)
    else:
        if foto and jpg:
            bot.enviar_foto(chat_id, jpg)
        bot.enviar_texto(chat_id, texto)


def notificar(texto, foto=False):
    """Envia para todos os chats vinculados. Retorna quantos receberam."""
    if bot is None:
        raise TelegramErro("token do Telegram não configurado (servidor/.env)")
    if not cfg["telegram_chats"]:
        raise TelegramErro("nenhum chat vinculado: envie /start para o bot")
    enviados = 0
    for c in cfg["telegram_chats"]:
        try:
            enviar(c["id"], texto, foto)
            enviados += 1
            tg["erro"] = None
        except TelegramErro as e:
            tg["erro"] = str(e)
    return enviados


def loop_alertas():
    """A cada 5 s verifica secoes vazias, camera offline e avisos pendentes (reposicao)."""
    global offline_alertado
    while True:
        time.sleep(5)
        with lock:
            pendentes = eventos[:]
            eventos.clear()
        if bot is None or not cfg["telegram_ativo"] or not cfg["telegram_chats"]:
            continue
        agora = time.time()
        try:
            for tipo, nome, estado in pendentes:
                if tipo == "reposta":
                    notificar(f"<b>Seção reposta</b>\n{html.escape(nome)} voltou a ter produto "
                              f"(agora <b>{estado.upper()}</b>).", foto=True)
                elif tipo == "online":
                    notificar("<b>Câmera de volta</b>\nO ESP32-CAM voltou a enviar fotos.")

            limite = cfg["alerta_vazio_min"] * 60
            vencidas = [i for i, e in list(estados_confirmados.items())
                        if e == "vazio" and i < len(cfg["secoes"])
                        and agora - desde.get(i, agora) >= limite
                        and agora - ultimo_alerta.get(i, 0) >= limite]
            if vencidas:
                linhas = [f"{html.escape(cfg['secoes'][i]['nome'])}: vazia há {duracao(agora - desde[i])}"
                          for i in vencidas]
                notificar("<b>Alerta: seção vazia</b>\n" + "\n".join(linhas), foto=True)
                for i in vencidas:
                    ultimo_alerta[i] = agora
                    alertadas.add(i)

            if (ultima_foto_ts is not None and not offline_alertado
                    and agora - ultima_foto_ts >= cfg["offline_min"] * 60):
                offline_alertado = True
                notificar(f"<b>Alerta: câmera offline</b>\nNenhuma foto recebida há "
                          f"{duracao(agora - ultima_foto_ts)}. Verifique a energia e o Wi-Fi do ESP32-CAM.")
        except TelegramErro as e:
            tg["erro"] = str(e)


def tratar_mensagem(msg):
    texto = (msg.get("text") or "").strip()
    chat = msg.get("chat") or {}
    chat_id = chat.get("id")
    if not texto.startswith("/") or chat_id is None:
        return
    comando = texto.split()[0][1:].split("@")[0].lower()
    vinculado = any(c["id"] == chat_id for c in cfg["telegram_chats"])

    if comando == "start":
        permitidos = chats_permitidos()
        if permitidos and chat_id not in permitidos:
            bot.enviar_texto(chat_id, f"Este chat não tem permissão. ID do chat: <code>{chat_id}</code>")
            return
        if not vinculado:
            nome = chat.get("title") or chat.get("first_name") or chat.get("username") or str(chat_id)
            cfg["telegram_chats"].append({"id": chat_id, "nome": nome})
            salvar_config()
        bot.enviar_texto(chat_id, "<b>Chat vinculado ao Monitor de Espaços Vazios.</b>\n"
                                  "Você vai receber os alertas aqui.\n\n"
                                  + "\n".join(f"/{c} - {d}" for c, d in COMANDOS))
    elif not vinculado:
        bot.enviar_texto(chat_id, "Envie /start para vincular este chat primeiro.")
    elif comando == "parar":
        cfg["telegram_chats"] = [c for c in cfg["telegram_chats"] if c["id"] != chat_id]
        salvar_config()
        bot.enviar_texto(chat_id, "Chat desvinculado. Envie /start para voltar a receber alertas.")
    elif comando == "status":
        enviar(chat_id, texto_status())
    elif comando == "foto":
        with lock:
            tem_foto = ultimo_anotado is not None
        if tem_foto:
            enviar(chat_id, texto_status(), foto=True)
        else:
            bot.enviar_texto(chat_id, "Ainda não há imagem da câmera.")
    else:
        bot.enviar_texto(chat_id, "Comandos:\n" + "\n".join(f"/{c} - {d}" for c, d in COMANDOS))


def loop_bot():
    """Recebe comandos por long polling (funciona sem IP publico)."""
    offset = None
    while True:
        try:
            for u in bot.atualizacoes(offset):
                offset = u["update_id"] + 1
                if "message" in u:
                    tratar_mensagem(u["message"])
            tg["erro"] = None
        except TelegramErro as e:
            tg["erro"] = str(e)
            time.sleep(5)
        except Exception as e:  # nunca derrubar a thread do bot
            tg["erro"] = f"erro ao tratar mensagem: {e}"
            time.sleep(1)


def iniciar_telegram():
    global bot
    token = os.environ.get("TELEGRAM_TOKEN", "").strip()
    if not token:
        return
    bot = Telegram(token)
    try:
        tg["bot"] = bot.nome_do_bot()
        bot.chamar("setMyCommands", data={"commands": json.dumps(
            [{"command": c, "description": d} for c, d in COMANDOS], ensure_ascii=False)})
    except TelegramErro as e:
        tg["erro"] = str(e)
    threading.Thread(target=loop_bot, daemon=True).start()
    threading.Thread(target=loop_alertas, daemon=True).start()


@app.post("/api/telegram/config")
def api_telegram_config():
    dados = request.get_json()
    if "telegram_ativo" in dados:
        cfg["telegram_ativo"] = bool(dados["telegram_ativo"])
    for k in ("alerta_vazio_min", "offline_min"):
        if k in dados:
            cfg[k] = min(max(float(dados[k]), 0.5), 1440)
    salvar_config()
    return jsonify(ok=True)


@app.post("/api/telegram/status")
def api_telegram_status():
    try:
        n = notificar(texto_status(), foto=True)
    except TelegramErro as e:
        return jsonify(ok=False, erro=str(e)), 400
    if n == 0:
        return jsonify(ok=False, erro=tg["erro"] or "falha no envio"), 502
    return jsonify(ok=True, enviados=n)


if __name__ == "__main__":
    iniciar_telegram()
    threading.Thread(target=loop_captura, daemon=True).start()
    app.run(host="0.0.0.0", port=5000, threaded=True)
