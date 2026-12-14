import os
import ssl
import asyncio
import logging
import websockets
import mattermostdriver.websocket as mm_websocket

log = logging.getLogger("richard-bot")


async def patched_connect(self, event_handler):
    # Схему берём из окружения (MM_SCHEME): https -> wss+SSL, http -> ws без SSL.
    # По умолчанию https, чтобы прод работал без изменений.
    scheme = os.getenv("MM_SCHEME", "https")

    if scheme == "https":
        context = ssl.create_default_context(purpose=ssl.Purpose.SERVER_AUTH)  # правильный клиентский контекст
        context.check_hostname = False   # не проверяем hostname сертификата
        context.verify_mode = ssl.CERT_NONE  # не проверяем сам сертификат
        ws_scheme = "wss"
        connect_kwargs = {"ssl": context}
    else:
        # локальный Mattermost по http -> WebSocket без шифрования
        ws_scheme = "ws"
        connect_kwargs = {}

    url = (
        f"{ws_scheme}://{self.options['url']}:{self.options['port']}"
        f"{self.options['basepath']}/websocket"
    )
    log.info("WebSocket подключается к %s", url)

    self._alive = True  # флаг что бот работает
    while self._alive:  # крутимся пока бот жив
        try:
            async with websockets.connect(url, **connect_kwargs) as websocket:
                await self._authenticate_websocket(websocket, event_handler)
                await self._start_loop(websocket, event_handler)
        except Exception as e:
            log.warning("WebSocket: обрыв (%s: %s), переподключение через 5 с", type(e).__name__, e)
            await asyncio.sleep(5)


def sslapply():
    mm_websocket.Websocket.connect = patched_connect