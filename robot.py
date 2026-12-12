"""Robot que vigila https://kokora.mx/admin/cursor y manda «siguiente tarjeta» cuando Cursor queda libre."""

import hashlib
import html
import json
import os
import re
import threading
import time
import traceback
import unicodedata
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from zoneinfo import ZoneInfo

from playwright.sync_api import sync_playwright

ENV = os.environ.get
BASE = ENV("KOKORA_URL", "https://kokora.mx").rstrip("/")
CONV = ENV("CONVERSACION", "plan-plataforma-2")
PAGE_URL = f"{BASE}/admin/cursor?c={CONV}"
USUARIO = ENV("KOKORA_USUARIO", "admin").strip().strip('"\'')
PASSWORD = ENV("KOKORA_PASSWORD", "").strip().strip('"\'')
PHONE = ENV("CALLMEBOT_PHONE", "")
APIKEY = ENV("CALLMEBOT_APIKEY", "")
CLAVE = ENV("CLAVE_ADMIN", "")
TG_TOKEN = ENV("TELEGRAM_BOT_TOKEN", "").strip()
TG_API = ENV("TELEGRAM_API", "https://api.telegram.org")
TG_CHAT_ENV = ENV("TELEGRAM_CHAT_ID", "").strip()
DOMINGO_HORA = int(ENV("DOMINGO_HORA", "20"))
INTERVALO = int(ENV("INTERVALO_SEGUNDOS", "60"))
MAX_ENVIOS_HORA = int(ENV("MAX_ENVIOS_HORA", "6"))
REPETIR_ALERTA_MIN = int(ENV("REPETIR_ALERTA_MIN", "30"))
ATASCO_HORAS = float(ENV("ATASCO_HORAS", "3"))
TRABADO_MIN = int(ENV("TRABADO_MIN", "10"))
LATIDO_URL = ENV("LATIDO_URL", "").strip()
SILENCIO_DESDE = int(ENV("SILENCIO_DESDE", "22"))
SILENCIO_HASTA = int(ENV("SILENCIO_HASTA", "7"))
MODO_PRUEBA = ENV("MODO_PRUEBA", "no").lower() in ("1", "si", "sí", "true", "yes")
ESTADO_ARCHIVO = ENV("ESTADO_ARCHIVO", "/data/estado.json" if os.path.isdir("/data") else "estado.json")
TZ = ZoneInfo(ENV("ZONA", "America/Mexico_City"))

FRASE_ALTO = "REVISA AHORA ANTES DE CONTINUAR"
MENSAJE = ENV("MENSAJE", (
    "Siguiente tarjeta. Si en la siguiente corrida necesitas algo de mí que sea indispensable para poder "
    "continuar, escribe hasta arriba del mensaje exacto REVISA AHORA ANTES DE CONTINUAR. Si esto no es "
    "indispensable para seguir, escribe hasta arriba la cadena PENDIENTES ANOTADOS EN BITACORA. "
    "SIGAMOS CON LA SIGUIENTE TARJETA"
))
ALERTA_ATENCION = "🚨🚨 NECESITO TU ATENCION PARA CONTINUAR 🚨🚨"

despertar = threading.Event()
lock = threading.Lock()
NAV = None


def plano(t: str) -> str:
    return unicodedata.normalize("NFD", t).encode("ascii", "ignore").decode().lower()


def log(*a):
    print(datetime.now(TZ).strftime("%d/%m %H:%M:%S"), *a, flush=True)


def cargar_estado():
    base = {"pausado": False, "ultimo_enviado": None, "alerta_de": None, "ultima_alerta": 0,
            "envios": [], "fallas": 0, "ultima_revision": None, "ultimo_estado": "arrancando",
            "pendientes_noche": [], "prueba": MODO_PRUEBA, "avisos": True, "silencio_on": True,
            "alerta_noche": True, "pausa_hasta": 0, "pausado_desde": 0, "recordar_horas": 0,
            "ultimo_recordatorio": 0}
    try:
        with open(ESTADO_ARCHIVO) as f:
            base.update(json.load(f))
    except Exception:
        pass
    return base


E = cargar_estado()
if MODO_PRUEBA:
    E["prueba"] = True


def guardar():
    try:
        with open(ESTADO_ARCHIVO, "w") as f:
            json.dump(E, f, ensure_ascii=False, indent=1)
    except Exception as ex:
        log("no pude guardar estado:", ex)


def es_silencio() -> bool:
    if not E.get("silencio_on", True):
        return False
    h = datetime.now(TZ).hour
    if SILENCIO_DESDE > SILENCIO_HASTA:
        return h >= SILENCIO_DESDE or h < SILENCIO_HASTA
    return SILENCIO_DESDE <= h < SILENCIO_HASTA


def tg(metodo: str, espera: int = 30, **params):
    req = urllib.request.Request(f"{TG_API}/bot{TG_TOKEN}/{metodo}",
                                 data=json.dumps(params).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=espera) as r:
        return json.loads(r.read().decode())


def tg_chat():
    return TG_CHAT_ENV or E.get("tg_chat")


def tg_foto(chat_id, png: bytes, caption: str):
    """Manda una imagen. Telegram no acepta la foto en el mismo formato que el texto."""
    limite = "----robot" + hashlib.sha1(png[:40]).hexdigest()[:12]
    campos = []
    for nombre, valor in (("chat_id", str(chat_id)), ("caption", caption[:1000])):
        campos.append(f"--{limite}\r\nContent-Disposition: form-data; name=\"{nombre}\"\r\n\r\n{valor}\r\n".encode())
    campos.append(
        f"--{limite}\r\nContent-Disposition: form-data; name=\"photo\"; filename=\"error.png\"\r\n"
        f"Content-Type: image/png\r\n\r\n".encode() + png + b"\r\n")
    campos.append(f"--{limite}--\r\n".encode())
    req = urllib.request.Request(
        f"{TG_API}/bot{TG_TOKEN}/sendPhoto", data=b"".join(campos),
        headers={"Content-Type": f"multipart/form-data; boundary={limite}"})
    with urllib.request.urlopen(req, timeout=40) as r:
        return json.loads(r.read().decode())


def avisar(texto: str, forzar: bool = False, botones=None, foto: bytes = None) -> bool:
    """Manda el aviso por Telegram si está conectado; si no, por WhatsApp (CallMeBot)."""
    hora = datetime.now(TZ).strftime("%H:%M")
    if TG_TOKEN and tg_chat():
        log("TELEGRAM:", texto)
        if not (forzar or E.get("avisos", True)):
            E["ultimo_wa"] = f"{hora} No mandé: los avisos están apagados"
            return False
        extra = {"reply_markup": {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in botones]]}} \
            if botones else {}
        for intento in range(1 if forzar else 3):
            try:
                if foto and not botones:
                    tg_foto(tg_chat(), foto, texto)
                else:
                    tg("sendMessage", chat_id=tg_chat(), text=texto, **extra)
                E["ultimo_wa"] = f"{hora} ✅ Telegram lo entregó"
                return True
            except Exception as ex:
                motivo = str(ex)[:160]
                log("telegram falló:", ex)
            if not forzar:
                time.sleep(5 * (intento + 1))
        E["ultimo_wa"] = f"{hora} ❌ Telegram no lo mandó: {motivo}"
        return False
    return callmebot(texto, forzar)


def callmebot(texto: str, forzar: bool = False) -> bool:
    log("WHATSAPP:", texto)
    hora = datetime.now(TZ).strftime("%H:%M")
    if not (PHONE and APIKEY):
        E["ultimo_wa"] = f"{hora} ❌ No mandé: falta CALLMEBOT_PHONE o CALLMEBOT_APIKEY en Railway"
        return False
    if not (forzar or E.get("avisos", True)):
        E["ultimo_wa"] = f"{hora} No mandé: los avisos por WhatsApp están apagados"
        return False
    url = "https://api.callmebot.com/whatsapp.php?" + urllib.parse.urlencode(
        {"phone": PHONE, "text": texto, "apikey": APIKEY})
    motivo = ""
    for intento in range(1 if forzar else 3):
        try:
            with urllib.request.urlopen(url, timeout=25) as r:
                cuerpo = r.read(3000).decode("utf-8", "ignore")
            limpio = " ".join(re.sub(r"<[^>]+>", " ", cuerpo).split())
            if "error" not in limpio.lower() and "invalid" not in limpio.lower():
                E["ultimo_wa"] = f"{hora} ✅ CallMeBot lo aceptó"
                return True
            motivo = limpio[:160]
        except Exception as ex:
            motivo = str(ex)[:160]
            log("callmebot falló:", ex)
        if not forzar:
            time.sleep(5 * (intento + 1))
    E["ultimo_wa"] = f"{hora} ❌ CallMeBot no lo mandó: {motivo}"
    return False


def aviso_falla(texto: str):
    """Avisos de que algo se trabó: de noche se guardan y se mandan a las 7."""
    if es_silencio():
        if texto not in E["pendientes_noche"]:
            E["pendientes_noche"].append(texto)
        return
    foto = None
    if NAV:
        foto = NAV.captura()
    avisar("⚠️ Robot siguiente tarjeta: " + texto, foto=foto)


def leer_pagina(texto: str) -> dict:
    """Saca de lo visible: si Cursor está libre y la respuesta más nueva de Cursor."""
    p = plano(texto)
    libre = "cursor esta libre" in p
    # «trabajando en tu mensaje» es el letrero viejo. Mientras la tarjeta de estado
    # no aparece, la página dice «trabajando en el mensaje anterior»: sigue ocupado, no es un error.
    # «en fila», «lleva rato sin respuesta» y «no pudo terminar» son letreros nuevos:
    # hay un mensaje pendiente, así que no se manda otro.
    ocupado = any(s in p for s in (
        "trabajando en ",
        "puedes escribir otro cuando responda",
        "esta con tu mensaje anterior",
        "esperando respuesta",
        "tu mensaje esta en fila",
        "lleva rato sin respuesta",
        "no pudo terminar",
    ))
    lineas = [l.strip() for l in texto.splitlines()]
    try:
        ini = next(i for i, l in enumerate(lineas) if plano(l).startswith("lo ultimo"))
    except StopIteration:
        ini = 0
    cab = re.compile(r"^(Cursor|Tú|Tu)\s*·", re.I)
    respuesta, cabecera, primero = None, None, None
    i = ini
    while i < len(lineas):
        m = cab.match(lineas[i])
        if m:
            quien = plano(m.group(1))
            primero = primero or quien
            if quien == "cursor":
                cuerpo = []
                j = i + 1
                while j < len(lineas) and not cab.match(lineas[j]):
                    cuerpo.append(lineas[j])
                    j += 1
                cabecera, respuesta = lineas[i], "\n".join(x for x in cuerpo if x)
                break
        i += 1
    huella = hashlib.sha1(f"{cabecera}|{(respuesta or '')[:300]}".encode()).hexdigest()[:12] if cabecera else None
    alto = bool(respuesta) and FRASE_ALTO.lower() in respuesta.lower()
    return {"libre": libre, "ocupado": ocupado, "cabecera": cabecera, "huella": huella,
            "alto": alto, "primero": primero, "inicio": (respuesta or "")[:160]}


class Navegador:
    def __init__(self):
        self.pw = sync_playwright().start()
        self.browser = None
        self.page = None
        self.creado = 0

    def abrir(self):
        self.cerrar()
        self.browser = self.pw.chromium.launch(args=[
            "--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu",
            "--disable-extensions", "--renderer-process-limit=1"])
        ctx = self.browser.new_context(locale="es-MX", viewport={"width": 1000, "height": 1400})
        self.page = ctx.new_page()
        self.page.set_default_timeout(45000)
        self.creado = time.time()

    def captura(self):
        try:
            if self.page:
                return self.page.screenshot(type="png")
        except Exception as ex:
            log("no pude sacar la captura:", ex)
        return None

    def ir(self, url: str):
        ultimo = None
        for intento in range(3):
            try:
                self.page.goto(url, wait_until="domcontentloaded")
                return
            except Exception as ex:
                ultimo = ex
                if "ERR_ABORTED" not in str(ex) or intento == 2:
                    raise
                log("la página cortó la carga, reintento")
                time.sleep(3)
        raise ultimo

    def cerrar(self):
        try:
            if self.browser:
                self.browser.close()
        except Exception:
            pass
        self.browser = None

    def asegurar(self):
        if not self.browser or time.time() - self.creado > 6 * 3600:
            self.abrir()

    def texto(self) -> str:
        self.asegurar()
        pg = self.page
        self.ir(PAGE_URL)
        pg.wait_for_timeout(2500)
        if "cursor" not in pg.url.split("?")[0].rsplit("/", 1)[-1]:
            self.login()
        try:
            pg.get_by_text(re.compile(r"Lo último|Lo ultimo", re.I)).first.wait_for(timeout=20000)
        except Exception:
            pass
        pg.wait_for_timeout(1000)
        return pg.inner_text("body")

    def login(self):
        if not PASSWORD:
            raise RuntimeError("Falta KOKORA_PASSWORD para entrar al admin")
        pg = self.page
        log("entrando al admin con la llave de emergencia…")
        # /entrar es el correo. La llave (usuario de Railway) sigue en /admin.
        if pg.get_by_label("Usuario").count() == 0:
            self.ir(f"{BASE}/admin")
            pg.wait_for_timeout(1500)
        pg.get_by_label("Usuario").fill(USUARIO)
        pg.get_by_label("Contraseña").fill(PASSWORD)
        try:
            pg.get_by_text("Recordar este celular").first.click()
        except Exception:
            pass
        # «Entrar con tu correo» también dice «Entrar». Sin exact=True Playwright
        # encuentra los dos y tira el clic; a la octava falla el proceso se mata.
        pg.get_by_role("button", name="Entrar", exact=True).click()
        for _ in range(45):
            pg.wait_for_timeout(1000)
            cuerpo = plano(pg.inner_text("body"))
            if "incorrecta" in cuerpo or pg.locator("input[type=password]").count() == 0:
                break
        pg.wait_for_timeout(1500)
        aviso = " ".join(pg.inner_text("body").split())[-200:]
        self.ir(PAGE_URL)
        pg.wait_for_timeout(2500)
        if "cursor" not in pg.url:
            pista = "la página dice «Credenciales incorrectas»" if "incorrecta" in plano(aviso) else f"la página dice: {aviso}"
            raise RuntimeError(f"No pude entrar al admin como «{USUARIO}» "
                               f"(contraseña de {len(PASSWORD)} caracteres): {pista}")

    def mandar(self, mensaje: str):
        pg = self.page
        caja = pg.get_by_placeholder(re.compile("Por ejemplo", re.I)).first
        caja.click()
        caja.fill(mensaje)
        pg.wait_for_timeout(500)
        pg.get_by_role("button", name=re.compile("Mandar a Cursor", re.I)).first.click()
        pg.wait_for_timeout(5000)


def ciclo(nav: Navegador):
    texto = nav.texto()
    d = leer_pagina(texto)
    E["ultima_revision"] = datetime.now(TZ).isoformat(timespec="seconds")
    E["ultima_lectura"] = d
    if not d["libre"] and not d["ocupado"]:
        raise RuntimeError("No encontré el letrero de estado en la página")
    E["fallas"] = 0

    if d["ocupado"]:
        E["ultimo_estado"] = "Cursor trabajando"
        E["ocupado_desde"] = E.get("ocupado_desde") or time.time()
        horas = (time.time() - E["ocupado_desde"]) / 3600
        if horas >= ATASCO_HORAS and not E.get("atasco_avisado"):
            E["atasco_avisado"] = True
            aviso_falla(f"Las tarjetas se detuvieron: Cursor lleva {horas:.1f} h trabajando en el mismo mensaje.")
        return
    E["ocupado_desde"], E["atasco_avisado"] = 0, False

    # Cursor libre
    if d["alto"]:
        E["ultimo_estado"] = "Esperándote: Cursor pidió REVISA AHORA"
        if E["alerta_de"] != d["huella"]:
            E["alerta_de"], E["ultima_alerta"] = d["huella"], time.time()
            if E.get("alerta_noche", True) or not es_silencio():
                avisar(ALERTA_ATENCION)
            else:
                E["ultima_alerta"] = 0
        elif not es_silencio() and time.time() - E["ultima_alerta"] > REPETIR_ALERTA_MIN * 60:
            E["ultima_alerta"] = time.time()
            avisar(ALERTA_ATENCION + " (recordatorio)")
        return

    if E["pausado"]:
        E["ultimo_estado"] = "Pausado por control remoto"
        return

    if d["huella"] and d["huella"] == E["ultimo_enviado"]:
        E["ultimo_estado"] = "Libre, pero ya mandé a esta respuesta; espero respuesta nueva"
        if time.time() - E.get("enviado_en", 0) > 3600 * 3:
            aviso_falla("Cursor quedó libre pero no contestó a mi último «siguiente tarjeta» en 3 h. Revísalo.")
            E["enviado_en"] = time.time()
        return

    ahora = time.time()
    E["envios"] = [t for t in E["envios"] if ahora - t < 3600]
    if len(E["envios"]) >= MAX_ENVIOS_HORA:
        E["ultimo_estado"] = "Límite de envíos por hora alcanzado"
        aviso_falla(f"Llegué al límite de {MAX_ENVIOS_HORA} envíos por hora; pauso hasta que baje.")
        return

    if E.get("prueba"):
        if E.get("prueba_huella") != d["huella"]:
            log("MODO PRUEBA: aquí mandaría «siguiente tarjeta»")
            E["prueba_huella"] = d["huella"]
        E["ultimo_estado"] = "Modo prueba: habría mandado (no mandé nada)"
        return

    log("Cursor libre → mando siguiente tarjeta. Respuesta:", d["cabecera"])
    nav.mandar(MENSAJE)
    d2 = leer_pagina(nav.texto())
    if d2["ocupado"] or d2["primero"] == "tu":
        E["ultimo_enviado"], E["enviado_en"] = d["huella"], ahora
        E["envios"].append(ahora)
        hoy = datetime.now(TZ).strftime("%Y-%m-%d")
        E["exitos_total"] = E.get("exitos_total", 0) + 1
        dias = E.get("exitos_dia", {})
        dias[hoy] = dias.get(hoy, 0) + 1
        E["exitos_dia"] = {k: v for k, v in dias.items() if k >= (datetime.now(TZ) - timedelta(days=14)).strftime("%Y-%m-%d")}
        E["historial"] = (E.get("historial", []) + [{"fecha": datetime.now(TZ).isoformat(timespec="minutes"),
                                                     "cabecera": d["cabecera"], "inicio": d["inicio"]}])[-200:]
        E["ultimo_estado"] = "Mandé siguiente tarjeta"
        log("envío confirmado")
    else:
        raise RuntimeError("Piqué «Mandar a Cursor» pero la página no confirmó el envío")


def revisar_pausa():
    ahora = time.time()
    if not E["pausado"]:
        return
    if E.get("pausa_hasta") and ahora >= E["pausa_hasta"]:
        E["pausado"], E["pausa_hasta"] = False, 0
        E["aviso_panel"] = datetime.now(TZ).strftime("%H:%M") + " Se acabó la pausa: el robot volvió a trabajar."
        log("fin de la pausa programada")
        return
    horas = E.get("recordar_horas") or 0
    desde = max(E.get("pausado_desde") or ahora, E.get("ultimo_recordatorio") or 0)
    if horas and not E.get("pausa_hasta") and not es_silencio() and ahora - desde >= horas * 3600:
        E["ultimo_recordatorio"] = ahora
        total = (ahora - (E.get("pausado_desde") or ahora)) / 3600
        avisar(f"⏰ El robot siguiente tarjeta lleva {total:.1f} h pausado. ¿Lo vuelves a prender?")


def resumen_fin_de_semana() -> str:
    hoy = datetime.now(TZ)
    sabado = (hoy - timedelta(days=(hoy.weekday() - 5) % 7)).strftime("%Y-%m-%d")
    hechos = [h for h in E.get("historial", []) if h["fecha"][:10] >= sabado]
    lineas = []
    for h in hechos:
        limpio = re.sub(r"PENDIENTES ANOTADOS EN BITACORA\.?|SIGAMOS CON LA SIGUIENTE TARJETA\.?", "",
                        h["inicio"], flags=re.I)
        primera = next((l.strip() for l in limpio.splitlines() if l.strip()), "(sin texto)")
        lineas.append(f"• {h['fecha'][8:10]}/{h['fecha'][5:7]} {h['fecha'][11:16]} — {primera[:90]}")
    if not lineas:
        return "🗓️ Este fin de semana el robot no mandó tarjetas."
    return (f"🗓️ Este fin de semana Cursor avanzó {len(lineas)} tarjeta(s). Respuestas a las que el robot "
            f"siguió:\n" + "\n".join(lineas[-25:]) + "\n\n¿Ya estás al tanto de estos cambios?")


def revisar_domingo():
    ahora = datetime.now(TZ)
    hoy = ahora.strftime("%Y-%m-%d")
    if ahora.weekday() == 6 and ahora.hour >= DOMINGO_HORA and E.get("domingo_preguntado") != hoy:
        E["domingo_preguntado"] = hoy
        avisar(resumen_fin_de_semana(), forzar=True,
               botones=[("✅ Ya los revisé", "visto"), ("⏰ Recuérdame mañana 9 am", "manana")])
    if E.get("recordar_lunes") and ahora.timestamp() >= E["recordar_lunes"]:
        E["recordar_lunes"] = 0
        avisar("⏰ Recordatorio: revisa los cambios que hizo Cursor el fin de semana.", forzar=True)


def texto_estado() -> str:
    lec = E.get("ultima_lectura") or {}
    hoy = datetime.now(TZ).strftime("%Y-%m-%d")
    pausa = ""
    if E["pausado"]:
        pausa = "\n⏸️ Pausado" + (" hasta " + datetime.fromtimestamp(E["pausa_hasta"], TZ).strftime("%d/%m %H:%M")
                                   if E.get("pausa_hasta") else ", sin hora de regreso")
    return (f"🤖 {E['ultimo_estado']}{pausa}\nÚltima revisión: {str(E.get('ultima_revision') or '—')[11:16]}"
            f" · fallas seguidas: {E['fallas']}\nTarjetas hoy: {E.get('exitos_dia', {}).get(hoy, 0)}"
            f"\nRespuesta más nueva: {lec.get('cabecera') or '—'}\n{(lec.get('inicio') or '')[:150]}")


def telegram_bucle():
    offset = 0
    while True:
        try:
            r = tg("getUpdates", espera=70, offset=offset, timeout=50)
        except Exception as ex:
            log("telegram getUpdates:", ex)
            time.sleep(15)
            continue
        for u in (r or {}).get("result", []):
            offset = u["update_id"] + 1
            try:
                telegram_mensaje(u)
            except Exception as ex:
                log("telegram mensaje:", ex)
            guardar()


def telegram_mensaje(u):
    if "callback_query" in u:
        cq = u["callback_query"]
        if str(cq["message"]["chat"]["id"]) != str(tg_chat()):
            return
        tg("answerCallbackQuery", callback_query_id=cq["id"])
        if cq["data"] == "visto":
            avisar("👍 Anotado: ya estás al tanto del fin de semana.", forzar=True)
        elif cq["data"] == "manana":
            lunes9 = (datetime.now(TZ) + timedelta(days=1)).replace(hour=9, minute=0, second=0)
            E["recordar_lunes"] = lunes9.timestamp()
            avisar("👌 Te lo recuerdo mañana a las 9 am.", forzar=True)
        return
    m = u.get("message") or {}
    chat = str((m.get("chat") or {}).get("id", ""))
    texto = (m.get("text") or "").strip()
    if not chat or not texto:
        return
    if texto.startswith("/start"):
        if texto.split(" ", 1)[-1] == galleta() and not TG_CHAT_ENV:
            E["tg_chat"] = chat
            tg("sendMessage", chat_id=chat, text=(
                "✅ Conectado. Aquí te avisaré si Cursor pide «REVISA AHORA», si el robot se traba o se detiene, "
                "y el domingo en la noche te preguntaré por los cambios del fin de semana.\n\n"
                f"Para que no se olvide al reiniciar, pon en Railway TELEGRAM_CHAT_ID = {chat}\n\n"
                "Comandos: /estado, /pausar, /pausar 2 (horas), /reanudar, /finde"))
        elif chat != str(tg_chat()):
            tg("sendMessage", chat_id=chat, text="Conéctame desde el panel del robot (botón «Conectar Telegram»).")
        return
    if chat != str(tg_chat()):
        return
    partes = texto.split()
    cmd = partes[0].split("@")[0].lower()
    if cmd == "/pausar":
        horas = float(partes[1].replace(",", ".")) if len(partes) > 1 and partes[1].replace(",", ".").replace(".", "", 1).isdigit() else 0
        pausar(horas)
    elif cmd == "/reanudar":
        E["pausado"], E["pausa_hasta"] = False, 0
        despertar.set()
    elif cmd == "/finde":
        return avisar(resumen_fin_de_semana(), forzar=True)
    elif cmd != "/estado":
        return avisar("Comandos: /estado, /pausar, /pausar 2 (horas), /reanudar, /finde", forzar=True)
    avisar(texto_estado(), forzar=True)


def pausar(horas=0):
    E["pausado"] = True
    E["pausado_desde"] = time.time()
    E["ultimo_recordatorio"] = 0
    E["pausa_hasta"] = time.time() + horas * 3600 if horas else 0


def bucle():
    nav = None
    while True:
        try:
            with lock:
                global NAV
                if nav is None:
                    nav = Navegador()
                NAV = nav
                if not es_silencio() and E["pendientes_noche"]:
                    avisar("⚠️ Robot siguiente tarjeta, en la noche pasó:\n- " + "\n- ".join(E["pendientes_noche"]))
                    E["pendientes_noche"] = []
                revisar_pausa()
                revisar_domingo()
                ciclo(nav)
        except Exception as ex:
            E["fallas"] += 1
            E["ultimo_estado"] = f"Error: {ex}"
            log("ERROR:", ex)
            traceback.print_exc()
            grave = "thread" in str(ex).lower() or "closed" in str(ex).lower()
            if E["fallas"] in (3, 30) or (E["fallas"] and E["fallas"] % 120 == 0):
                aviso_falla(f"Llevo {E['fallas']} revisiones fallidas seguidas. Último error: {ex}")
            if nav and (grave or E["fallas"] >= 3):
                nav.cerrar()
            if grave or E["fallas"] >= 8:
                log("demasiadas fallas: me reinicio para soltar el navegador")
                guardar()
                os._exit(1)
        guardar()
        latido()
        despertar.wait(INTERVALO if E["fallas"] < 3 else min(300, INTERVALO * 2))
        despertar.clear()


def conectar_tg() -> str:
    if not TG_TOKEN:
        return "<small>Telegram: falta TELEGRAM_BOT_TOKEN en Railway.</small>"
    if tg_chat():
        return f"<small>Telegram conectado (chat {html.escape(str(tg_chat()))}).</small>"
    try:
        if not E.get("tg_bot"):
            E["tg_bot"] = tg("getMe")["result"]["username"]
    except Exception as ex:
        return f"<small class='err'>Telegram: el token no funciona ({html.escape(str(ex)[:80])}).</small>"
    return (f'<a class="accion llena" style="display:block;text-align:center;text-decoration:none;margin-top:8px" '
            f'href="https://t.me/{E["tg_bot"]}?start={galleta()}">Conectar Telegram</a>')


def galleta():
    return hashlib.sha256(("robot:" + CLAVE).encode()).hexdigest()[:32]


CABEZA = """<!doctype html><html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="apple-mobile-web-app-capable" content="yes"><meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="Robot tarjeta"><title>Robot tarjeta</title><style>
body{font-family:system-ui,sans-serif;background:#f5f3ef;margin:0;padding:16px;color:#222}
main{max-width:520px;margin:auto} h1{font-size:20px}
.card{background:#fff;border-radius:14px;padding:14px;margin:12px 0;box-shadow:0 1px 3px #0001}
.fila{display:flex;justify-content:space-between;align-items:center;gap:12px;padding:10px 0;border-bottom:1px solid #eee}
.fila:last-child{border:0} small{display:block;color:#777;margin-top:2px}
.sw{min-width:64px;padding:8px;border-radius:20px;border:0;background:#ddd;font-weight:600}
.sw.on{background:#7b6cc4;color:#fff}
.accion{width:100%;padding:12px;margin:4px 0;border-radius:10px;border:1px solid #7b6cc4;background:#fff;color:#5a4aa8;font-size:15px}
.accion.llena{background:#7b6cc4;color:#fff}
input[type=password]{width:100%;box-sizing:border-box;padding:12px;font-size:16px;border:1px solid #ccc;border-radius:10px}
.aviso{background:#eee9fb;color:#3d2f86}
.num{width:64px;padding:6px;font-size:16px;border:1px solid #ccc;border-radius:8px}
.estado{font-size:17px;font-weight:600} .err{color:#b3261e}
</style></head><body><main>"""

LOGIN = """<h1>Robot «siguiente tarjeta»</h1><form method="post" action="/entrar" class="card">
<label>Contraseña<br><input type="password" name="clave" autocomplete="current-password" autofocus></label>
<p><label><input type="checkbox" name="recordar" checked> Recordarme en este celular</label></p>
{error}<button class="accion llena">Entrar</button></form>"""


INTERRUPTORES = {
    "pausado": ("Pausar el robot", "Sí = deja de mandar «siguiente tarjeta» (sigue mirando la página).", False),
    "prueba": ("Modo prueba", "Sí = solo dice lo que haría, no manda nada a Cursor.", False),
    "avisos": ("Mandarme avisos", "Por Telegram (o WhatsApp si no hay Telegram): 🚨, si se traba o se detiene, "
               "y el resumen del domingo. No = ningún aviso.", True),
    "silencio_on": ("Callar avisos de falla de 22 a 7", "Sí = si se traba de noche, te lo cuenta a las 7 am.", True),
    "alerta_noche": ("La 🚨 sí me despierta", "Sí = la 🚨 llega aunque sea de noche. No = espera a las 7 am.", True),
}


class Control(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def responder(self, code, cuerpo):
        b = json.dumps(cuerpo, ensure_ascii=False, indent=1).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.end_headers()
        self.wfile.write(b)

    def manejar(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        if u.path == "/salud":
            silencio = segundos_sin_revisar()
            recien = time.time() - E.get("arranque", time.time()) < TRABADO_MIN * 60
            if not recien and (silencio is None or silencio >= TRABADO_MIN * 60):
                return self.responder(500, {"ok": False, "minutos_sin_revisar": None if silencio is None else round(silencio / 60)})
            return self.responder(200, {"ok": True})
        if u.path == "/entrar" and self.command == "POST":
            datos = urllib.parse.parse_qs(self.rfile.read(int(self.headers.get("Content-Length", 0))).decode())
            if CLAVE and datos.get("clave", [""])[0] == CLAVE:
                edad = "; Max-Age=31536000" if datos.get("recordar") else ""
                self.send_response(303)
                self.send_header("Set-Cookie", f"robot={galleta()}; Path=/; HttpOnly; Secure; SameSite=Strict{edad}")
                self.send_header("Location", "/panel")
                return self.end_headers()
            return self.pagina(LOGIN.format(error="<p class='err'>Contraseña incorrecta</p>"))
        if u.path == "/salir":
            self.send_response(303)
            self.send_header("Set-Cookie", "robot=; Path=/; Max-Age=0")
            self.send_header("Location", "/")
            return self.end_headers()
        if not self.autorizado(q):
            if u.path in ("/", "/panel"):
                return self.pagina(LOGIN.format(error=""))
            return self.responder(403, {"error": "clave incorrecta"})
        if u.path in ("/", "/panel"):
            return self.panel()
        if u.path == "/accion" and self.command == "POST":
            que = q.get("que", [""])[0]
            datos = urllib.parse.parse_qs(self.rfile.read(int(self.headers.get("Content-Length", 0) or 0)).decode())

            def numero(nombre):
                try:
                    return max(0.0, min(720.0, float(datos.get(nombre, ["0"])[0].replace(",", "."))))
                except ValueError:
                    return 0.0
            hora = datetime.now(TZ).strftime("%H:%M")
            if que == "pausado":
                if E["pausado"]:
                    E["pausado"], E["pausa_hasta"] = False, 0
                else:
                    pausar()
            elif que in INTERRUPTORES:
                E[que] = not E.get(que, INTERRUPTORES[que][2])
            elif que == "pausar_horas":
                h = numero("horas")
                if h:
                    pausar(h)
                    fin = datetime.fromtimestamp(E["pausa_hasta"], TZ).strftime("%d/%m %H:%M")
                    E["aviso_panel"] = f"{hora} Pausado {h:g} h: vuelve solo el {fin}."
            elif que == "recordar":
                E["recordar_horas"] = numero("horas")
                E["aviso_panel"] = (f"{hora} Si lo pausas sin hora de regreso, te recuerdo "
                                    f"cada {E['recordar_horas']:g} h." if E["recordar_horas"] else
                                    f"{hora} Recordatorio de pausa apagado.")
            if que == "revisar":
                E["aviso_panel"] = f"{hora} Pediste revisar: en unos segundos cambia «última revisión»."
                despertar.set()
            elif que == "probar_wa":
                avisar("✅ Robot siguiente tarjeta: prueba de aviso", forzar=True)
                E["aviso_panel"] = "Prueba de aviso: " + E.get("ultimo_wa", "")
            elif que == "reenviar":
                E["ultimo_enviado"] = None
                libre = (E.get("ultima_lectura") or {}).get("libre")
                E["aviso_panel"] = (f"{hora} Mandaré «siguiente tarjeta» ahora mismo." if libre else
                                    f"{hora} Cursor está trabajando: lo mandaré en cuanto quede libre.")
                despertar.set()
            guardar()
            self.send_response(303)
            self.send_header("Location", "/panel")
            return self.end_headers()
        if u.path == "/pausar":
            pausar()
        elif u.path == "/reanudar":
            E["pausado"] = False
            despertar.set()
        elif u.path in ("/aviso", "/revisar"):
            despertar.set()
        elif u.path == "/prueba-whatsapp":
            avisar("✅ Robot siguiente tarjeta: prueba de aviso", forzar=True)
        elif u.path != "/estado":
            return self.responder(404, {"error": "no existe"})
        guardar()
        vista = {k: E[k] for k in ("pausado", "ultimo_estado", "ultima_revision", "fallas", "pendientes_noche")}
        vista["ultima_lectura"] = E.get("ultima_lectura")
        vista["silencio_ahora"] = es_silencio()
        self.responder(200, vista)

    def autorizado(self, q):
        if CLAVE and q.get("clave", [""])[0] == CLAVE:
            return True
        galletas = self.headers.get("Cookie") or ""
        return bool(CLAVE) and f"robot={galleta()}" in galletas.replace(" ", "").split(";")

    def pagina(self, cuerpo):
        b = (CABEZA + cuerpo + "</main></body></html>").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def panel(self):
        filas = ""
        for k, (titulo, ayuda, defecto) in INTERRUPTORES.items():
            on = E.get(k, defecto)
            filas += (f'<form method="post" action="/accion?que={k}" class="fila"><div><b>{titulo}</b>'
                      f'<small>{ayuda}</small></div><button class="sw {"on" if on else ""}">'
                      f'{"Sí" if on else "No"}</button></form>')
        botones = "".join(
            f'<form method="post" action="/accion?que={k}"><button class="accion">{t}</button></form>'
            for k, t in (("revisar", "Revisar ahora"), ("probar_wa", "Probar aviso"),
                         ("reenviar", "Volver a mandar «siguiente tarjeta»")))
        lec = E.get("ultima_lectura") or {}
        cursor = "libre" if lec.get("libre") else "trabajando" if lec.get("ocupado") else "sin dato"
        esc = html.escape
        pausa_txt = ""
        if E["pausado"] and E.get("pausa_hasta"):
            fin = datetime.fromtimestamp(E["pausa_hasta"], TZ).strftime("%d/%m %H:%M")
            pausa_txt = f"<small>Pausado hasta el {fin}; luego vuelve solo.</small>"
        elif E["pausado"] and E.get("pausado_desde"):
            ini = datetime.fromtimestamp(E["pausado_desde"], TZ).strftime("%d/%m %H:%M")
            pausa_txt = f"<small>Pausado desde el {ini}, sin hora de regreso.</small>"
        cuerpo = f"""<h1>Robot «siguiente tarjeta»</h1>
<div class="card"><div class="estado {"err" if E["fallas"] else ""}">{esc(str(E["ultimo_estado"]))}</div>
<small>Cursor: {cursor} · última revisión {esc(str(E.get("ultima_revision") or "—"))[11:16]}
· fallas seguidas: {E["fallas"]}{" · horario de silencio" if es_silencio() else ""}</small>
<small>Respuesta más nueva: {esc(str(lec.get("cabecera") or "—"))}<br>{esc((lec.get("inicio") or "")[:120])}</small></div>
{f'<div class="card aviso">{esc(E["aviso_panel"])}</div>' if E.get("aviso_panel") else ""}
<div class="card"><b>Cursor activado con éxito</b><small>Hoy: {E.get("exitos_dia", {}).get(datetime.now(TZ).strftime("%Y-%m-%d"), 0)}
· desde que arrancó el robot: {E.get("exitos_total", 0)}</small>
<small>Último aviso: {esc(E.get("ultimo_wa") or "ninguno todavía")}</small>{conectar_tg()}</div>
<div class="card">{filas}</div>
<div class="card"><b>Pausas</b>{pausa_txt}
<form method="post" action="/accion?que=pausar_horas" class="fila"><div>Pausar solo por
<input name="horas" type="number" min="0.5" step="0.5" value="2" class="num"> horas</div>
<button class="sw on">Pausar</button></form>
<form method="post" action="/accion?que=recordar" class="fila"><div>Si lo pauso sin hora de regreso, recuérdame cada
<input name="horas" type="number" min="0" step="0.5" value="{E.get("recordar_horas") or 0:g}" class="num"> horas
<small>0 = sin recordatorio. Respeta el silencio de 22 a 7.</small></div>
<button class="sw on">Guardar</button></form></div>
<div class="card">{botones}</div>
<small>Se actualiza solo cada 30 s · <a href="/salir">Salir</a></small><script>setTimeout(()=>location.reload(),30000)</script>"""
        self.pagina(cuerpo)

    do_GET = manejar
    do_POST = manejar


def segundos_sin_revisar() -> float | None:
    rev = E.get("ultima_revision")
    if not rev:
        return None
    try:
        return time.time() - datetime.fromisoformat(rev).timestamp()
    except ValueError:
        return None


def latido():
    """Avisa a un vigilante de afuera (healthchecks.io) de que este ciclo sí terminó."""
    if not LATIDO_URL:
        return
    try:
        urllib.request.urlopen(LATIDO_URL, timeout=15)
    except Exception as ex:
        log("latido falló:", ex)


def vigilar_trabado():
    """Si el navegador se queda colgado, el ciclo no avisa nunca. Este hilo sí puede."""
    arranque = time.time()
    while True:
        time.sleep(60)
        if time.time() - arranque < TRABADO_MIN * 60:
            continue
        silencio = segundos_sin_revisar()
        if silencio is None:
            silencio = time.time() - arranque
        if silencio < TRABADO_MIN * 60:
            continue
        if not es_silencio():
            avisar(f"⚠️ El robot se trabó: lleva {silencio / 60:.0f} min sin poder revisar la página. "
                   "Lo reinicio ahora.", forzar=True)
        log("trabado: salgo para que Railway me vuelva a levantar")
        os._exit(1)


def main():
    E["arranque"] = time.time()
    log(f"Robot arrancó. Vigilo {PAGE_URL} cada {INTERVALO}s. Modo prueba: {MODO_PRUEBA}")
    srv = HTTPServer(("0.0.0.0", int(ENV("PORT", "8000"))), Control)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    threading.Thread(target=vigilar_trabado, daemon=True).start()
    if TG_TOKEN:
        threading.Thread(target=telegram_bucle, daemon=True).start()
        if tg_chat():
            avisar("🔄 El robot se reinició y sigue vigilando.", forzar=True)
    bucle()


if __name__ == "__main__":
    main()
