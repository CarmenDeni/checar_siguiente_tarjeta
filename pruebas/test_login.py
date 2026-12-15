"""El login pica «Entrar» de la llave, no «Entrar con tu correo».

Arranca la página falsa, entra y confirma que no tocó el botón del correo.
"""

import json
import os
import subprocess
import sys
import time
import urllib.request

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["KOKORA_URL"] = "http://127.0.0.1:8766"
os.environ["KOKORA_USUARIO"] = "admin"
os.environ["KOKORA_PASSWORD"] = "secreta"
os.environ["ESTADO_ARCHIVO"] = "/tmp/robot-test-estado.json"
os.environ["CLAVE_ADMIN"] = "x"
os.environ["PUERTO"] = "8766"

sys.path.insert(0, RAIZ)
import robot  # noqa: E402


def letreros():
    casos = [
        ("Cursor está libre: lo que mandes lo toma en cuanto la compu del vigilante esté prendida.", True, False),
        ("Cursor está trabajando en tu mensaje. Cuando termine, aparece aquí abajo.", False, True),
        ("Tu mensaje está en fila: Cursor lo toma en cuanto la compu del vigilante esté prendida.", False, True),
        ("Tu mensaje lleva rato sin respuesta: quizá la compu del vigilante está apagada.", False, True),
        ("La última vez Cursor no pudo terminar. Puedes pedírselo de nuevo.", False, True),
    ]
    for texto, libre, ocupado in casos:
        d = robot.leer_pagina(texto)
        if d["libre"] != libre or d["ocupado"] != ocupado:
            raise SystemExit(f"letrero mal leído: {texto!r} -> {d}")


def main():
    letreros()
    base = os.environ["KOKORA_URL"]
    falsa = subprocess.Popen([sys.executable, os.path.join(RAIZ, "pruebas", "pagina_falsa.py")])
    nav = None
    try:
        for _ in range(50):
            try:
                urllib.request.urlopen(base + "/_control", timeout=1).read()
                break
            except Exception:
                time.sleep(0.1)
        else:
            raise SystemExit("la página falsa no arrancó")
        nav = robot.Navegador()
        nav.abrir()
        nav.ir(robot.PAGE_URL)
        nav.page.wait_for_timeout(400)
        nav.login()
        if "cursor" not in nav.page.url:
            raise SystemExit(f"no entré al chat: {nav.page.url}")
        control = json.loads(urllib.request.urlopen(base + "/_control", timeout=5).read().decode())
        if control.get("correo"):
            raise SystemExit(f"picó el correo: {control}")
    finally:
        if nav:
            nav.cerrar()
        falsa.terminate()
        falsa.wait(timeout=5)
    print("ok: entró con la llave y no picó «Entrar con tu correo»")


if __name__ == "__main__":
    main()
