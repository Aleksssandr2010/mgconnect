"""In-process WebSocket hub. WS is a notification channel only; the event log and inbox are the source of truth."""
import asyncio
import json
import threading
from collections import defaultdict


class Hub:
    def __init__(self):
        self.loop: asyncio.AbstractEventLoop | None = None
        self.conns: dict[str, dict[int, set]] = defaultdict(lambda: defaultdict(set))
        self.lock = threading.Lock()

    def bind(self, loop):
        self.loop = loop

    def add(self, user_id: str, device_id: int, ws) -> bool:
        with self.lock:
            first = not self.conns[user_id]
            self.conns[user_id][device_id].add(ws)
            return first

    def remove(self, user_id: str, device_id: int, ws) -> bool:
        with self.lock:
            devs = self.conns.get(user_id)
            if not devs:
                return False
            devs[device_id].discard(ws)
            if not devs[device_id]:
                del devs[device_id]
            if not devs:
                del self.conns[user_id]
                return True
            return False

    def online(self, user_id: str) -> bool:
        with self.lock:
            return bool(self.conns.get(user_id))

    def online_devices(self, user_id: str) -> list[int]:
        with self.lock:
            return list(self.conns.get(user_id, {}).keys())

    def _targets(self, user_id: str, device_id: int | None = None, exclude: int | None = None):
        with self.lock:
            devs = self.conns.get(user_id, {})
            out = []
            for d, socks in devs.items():
                if (device_id is None or d == device_id) and d != exclude:
                    out.extend(socks)
            return out

    def _dispatch(self, sockets, text: str):
        async def go():
            for ws in sockets:
                try:
                    await ws.send_text(text)
                except Exception:
                    pass
        if not sockets or self.loop is None:
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self.loop:
            asyncio.ensure_future(go())
        else:
            self.loop.call_soon_threadsafe(lambda: asyncio.ensure_future(go()))

    def send_user(self, user_id: str, msg: dict, exclude_device: int | None = None):
        self._dispatch(self._targets(user_id, exclude=exclude_device), json.dumps(msg, separators=(",", ":")))

    def send_device(self, user_id: str, device_id: int, msg: dict) -> bool:
        socks = self._targets(user_id, device_id=device_id)
        self._dispatch(socks, json.dumps(msg, separators=(",", ":")))
        return bool(socks)

    def close_device(self, user_id: str, device_id: int, code: int = 4001):
        socks = self._targets(user_id, device_id=device_id)

        async def go():
            for ws in socks:
                try:
                    await ws.close(code=code)
                except Exception:
                    pass
        if socks and self.loop:
            self.loop.call_soon_threadsafe(lambda: asyncio.ensure_future(go()))


hub = Hub()
