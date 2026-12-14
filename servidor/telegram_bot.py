"""
Cliente minimo da API de bots do Telegram (so usa `requests`).

Funciona localmente, sem hospedagem: o envio usa HTTPS de saida e o recebimento de comandos
usa "long polling" (getUpdates), entao nao precisa de IP publico nem de webhook.
"""
import requests

API = "https://api.telegram.org/bot{token}/{metodo}"


class TelegramErro(RuntimeError):
    pass


class Telegram:
    def __init__(self, token):
        self.token = token.strip()

    def _limpar(self, texto):
        # mensagens de erro do requests incluem a URL, que contem o token: nunca expor
        return str(texto).replace(self.token, "<token>")

    def chamar(self, metodo, timeout=20, **kwargs):
        try:
            r = requests.post(API.format(token=self.token, metodo=metodo), timeout=timeout, **kwargs)
            dados = r.json()
        except (requests.RequestException, ValueError) as e:
            raise TelegramErro(self._limpar(e)) from None
        if not dados.get("ok"):
            raise TelegramErro(self._limpar(dados.get("description", "erro desconhecido")))
        return dados["result"]

    def nome_do_bot(self):
        return self.chamar("getMe")["username"]

    def enviar_texto(self, chat_id, texto):
        return self.chamar("sendMessage", data={"chat_id": chat_id, "text": texto, "parse_mode": "HTML"})

    def enviar_foto(self, chat_id, jpg, legenda=""):
        return self.chamar("sendPhoto", timeout=40,
                           data={"chat_id": chat_id, "caption": legenda[:1024], "parse_mode": "HTML"},
                           files={"photo": ("status.jpg", jpg, "image/jpeg")})

    def atualizacoes(self, offset=None, espera=25):
        """Long polling: segura a conexao ate `espera` segundos esperando novas mensagens."""
        dados = {"timeout": espera, "allowed_updates": '["message"]'}
        if offset is not None:
            dados["offset"] = offset
        return self.chamar("getUpdates", timeout=espera + 10, data=dados)
