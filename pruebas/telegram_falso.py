"""Imitación mínima de la API de Telegram para probar el robot."""

import json
import queue
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

entrantes = queue.Queue()
enviados = []
n = [0]


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def ok(self, data):
        b = json.dumps({"ok": True, "result": data}).encode()
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        self.ok(enviados)

    def do_POST(self):
        cuerpo = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        metodo = self.path.rsplit("/", 1)[-1]
        if metodo == "_meter":
            n[0] += 1
            cuerpo["update_id"] = n[0]
            entrantes.put(cuerpo)
            return self.ok(True)
        if metodo == "getMe":
            return self.ok({"username": "robot_tarjeta_bot"})
        if metodo == "getUpdates":
            try:
                return self.ok([entrantes.get(timeout=2)])
            except queue.Empty:
                return self.ok([])
        if metodo == "sendMessage":
            enviados.append(cuerpo)
        self.ok(True)


ThreadingHTTPServer(("127.0.0.1", 8790), H).serve_forever()
