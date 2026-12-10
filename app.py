import logging
import os
import shutil
import sys
from collections import deque
from datetime import datetime

import yaml
from fastapi import Body, FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

import db
from aprs_client import AprsFeeds, MsgScheduler
from esp32_log_listener import start_listener as start_esp32_log_listener

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("app")
esp32_log = logging.getLogger("esp32")

# Buffer em memoria com as ultimas linhas de log recebidas do firmware do
# LU6JMF-10 via UDP (ver esp32_log_listener.py) - alimenta a aba "Log ESP32"
# no dashboard. So RAM (nao grava em disco), zera a cada reinicio do app -
# e so pra diagnostico ao vivo, nao e historico permanente.
ESP32_LOG_MAXLEN = 300
esp32_log_buffer = deque(maxlen=ESP32_LOG_MAXLEN)

# Bump isso a cada release (tem que bater com a tag "vX.Y.Z" no GitHub) — é o
# que a aba "Sobre" usa pra comparar com a última Release e avisar de
# atualização disponível.
APP_VERSION = "2.0.0"
APP_NAME = "APRS Plus"  # 2.0.0: /api/version devolve isto - é como um segundo APRS Plus reconhece o primeiro
GITHUB_REPO = "marceloferreirachile/aprs-dashboard"

# BASE_DIR: onde ficam os arquivos empacotados (templates, config.yaml.example)
# — read-only quando rodando como executável (PyInstaller).
# DATA_DIR: onde gravamos config.yaml e o banco — precisa ser gravável E
# sobreviver a atualizações (baixar um app novo não pode apagar o histórico).
#
# No Windows/Linux o executável é um arquivo solto, então "do lado dele"
# funciona. No macOS, porém, o executável fica DENTRO do bundle .app
# (Contents/MacOS/...) — gravar dados ali significa que cada novo download
# vem com um .app diferente e o histórico do antigo fica preso lá dentro,
# perdido. Por isso usamos a pasta padrão de dados de app de cada sistema
# (a mesma ideia em todos: um lugar fixo, fora do próprio executável).
def _default_data_dir():
    if sys.platform == "darwin":
        base = os.path.expanduser("~/Library/Application Support")
    elif sys.platform == "win32":
        base = os.environ.get("APPDATA") or os.path.expanduser("~\\AppData\\Roaming")
    else:
        base = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    path = os.path.join(base, "APRSPlus")
    os.makedirs(path, exist_ok=True)
    _copy_old_data(os.path.join(base, "APRSDashboard"), path)
    return path


def _copy_old_data(old_dir, new_dir):
    """2.0.0: o app passou a se chamar APRS Plus e a pasta de dados mudou de
    "APRSDashboard" para "APRSPlus". Na primeira vez que abre, COPIA (não move)
    config.yaml e o banco da pasta antiga - a pasta antiga fica intacta como
    backup, ninguém perde histórico. Só roda se a pasta nova ainda não tem
    config.yaml (ou seja, uma vez só)."""
    if os.path.exists(os.path.join(new_dir, "config.yaml")):
        return
    if not os.path.isdir(old_dir):
        return
    try:
        import sqlite3
        # config.yaml por último: ele é a marca de "já copiei" (ver acima),
        # então se algo falhar no meio a cópia é tentada de novo na próxima vez.
        names = sorted(os.listdir(old_dir), key=lambda n: n == "config.yaml")
        for name in names:
            src = os.path.join(old_dir, name)
            dst = os.path.join(new_dir, name)
            if not os.path.isfile(src) or (os.path.exists(dst) and not name.endswith(".db")):
                continue
            if name.endswith((".db-wal", ".db-shm")):
                continue  # o backup do sqlite abaixo já inclui o que estiver no WAL
            if name.endswith(".db"):
                # backup do próprio sqlite: cópia consistente mesmo que o app
                # antigo ainda esteja aberto gravando no banco.
                s_conn = sqlite3.connect(src)
                d_conn = sqlite3.connect(dst)
                try:
                    s_conn.backup(d_conn)
                finally:
                    d_conn.close()
                    s_conn.close()
            else:
                shutil.copy2(src, dst)
        log.info("Dados copiados de %s para %s", old_dir, new_dir)
    except Exception as e:
        log.warning("Não consegui copiar os dados de %s: %s", old_dir, e)


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if getattr(sys, "frozen", False):
    DATA_DIR = _default_data_dir()
else:
    DATA_DIR = BASE_DIR
CONFIG_PATH = os.path.join(DATA_DIR, "config.yaml")


def _safe_int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def load_config():
    if not os.path.exists(CONFIG_PATH):
        example = os.path.join(BASE_DIR, "config.yaml.example")
        shutil.copy(example, CONFIG_PATH)
        log.warning(
            "config.yaml não existia — criei uma cópia de config.yaml.example. "
            "Edite %s com os dados do SEU digi antes de usar de verdade.",
            CONFIG_PATH,
        )
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def _ensure_msg_tab_defaults(cfg):
    """config.yaml de quem já usava o app antes da Fase 2 não tem "msg_tab" -
    preenche com os defaults do example, sem tocar em nada que já existia."""
    if not cfg.get("msg_tab"):
        example_path = os.path.join(BASE_DIR, "config.yaml.example")
        with open(example_path, "r", encoding="utf-8") as f:
            example = yaml.safe_load(f) or {}
        cfg["msg_tab"] = example.get("msg_tab", {"bln": [], "objects": []})
    return cfg


config = load_config()
config = _ensure_msg_tab_defaults(config)
db.configure(os.path.join(DATA_DIR, config.get("database", {}).get("path", "aprs_dashboard.db")))
db.init_db()

app = FastAPI(title="APRS Plus")


def _make_message_sender():
    """Não usa feeds.make_message_sender diretamente (bound method) porque
    /api/settings troca o objeto feeds inteiro quando a config muda - olhando
    sempre app.state.feeds na hora da chamada, o MsgScheduler nunca fica
    preso numa conexão/config velha."""
    feeds = getattr(app.state, "feeds", None)
    return feeds.make_message_sender() if feeds else None


def _save_config_to_disk():
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        yaml.safe_dump(config, f, allow_unicode=True, sort_keys=False)


@app.on_event("startup")
def startup():
    feeds = AprsFeeds(config)
    feeds.start()
    app.state.feeds = feeds

    scheduler = MsgScheduler(config, make_sender=_make_message_sender)
    scheduler.on_change = _save_config_to_disk
    scheduler.start()
    app.state.msg_scheduler = scheduler

    # Log de diagnostico do firmware do LU6JMF-10 (build "2.1.3-netlog" em
    # diante) chega aqui por UDP broadcast na porta 9999 - nao depende do IP
    # de nenhum dos dois lados. So aparece linha se o rádio estiver rodando
    # essa build e conectado no WiFi; sem ela, este listener so fica ocioso.
    def _on_esp32_log_line(line, ip):
        esp32_log.info("[%s] %s", ip, line)
        esp32_log_buffer.append({
            "ts": datetime.now().strftime("%H:%M:%S"),
            "ip": ip,
            "line": line,
        })

    app.state.esp32_log_stop = start_esp32_log_listener(on_line=_on_esp32_log_line)

    log.info("Feeds e MsgScheduler iniciados para %s", config["digi"]["callsign"])


@app.on_event("shutdown")
def shutdown():
    feeds = getattr(app.state, "feeds", None)
    if feeds:
        feeds.stop()
    scheduler = getattr(app.state, "msg_scheduler", None)
    if scheduler:
        scheduler.stop()


@app.get("/", response_class=HTMLResponse)
def index():
    path = os.path.join(BASE_DIR, "templates", "dashboard.html")
    with open(path, "r", encoding="utf-8") as f:
        html = f.read()
    return html.replace("__DIGI_CALLSIGN__", config["digi"]["callsign"])


@app.get("/api/config")
def api_config():
    return {
        "digi_callsign": config["digi"]["callsign"],
        "digi_lat": config["digi"]["lat"],
        "digi_lon": config["digi"]["lon"],
    }


@app.get("/api/map/path/{station}")
def api_map_path(station: str):
    """2.0.0: caminho do último pacote da estação (para desenhar ao passar o mouse)."""
    return db.station_path(station[:12], config["digi"]["callsign"]) or {"hops": []}


@app.get("/api/map/stations")
def api_map_stations():
    """Indicativos com posição conhecida - lista do campo de busca do Mapa."""
    return db.known_stations()


@app.get("/api/map")
def api_map(hours: int = Query(720, ge=0, le=24 * 3650), station: str | None = Query(None, max_length=12)):
    """2.0.0: dados da aba Mapa. hours=0 -> todo o histórico.
    station=<indicativo> -> alcance de outra estação (ver db.map_data_other)."""
    my = config["digi"]["callsign"]
    st = (station or "").strip().upper()
    if st and st != my.upper():
        d = db.map_data_other(st, hours=hours)
        d["mine"] = False
        d["now"] = db.now_iso()
        return d
    d = db.map_data(my, hours=hours)
    d["mine"] = True
    d["home"] = {
        "c": config["digi"]["callsign"],
        "la": config["digi"]["lat"],
        "lo": config["digi"]["lon"],
        "phg": d.pop("home_phg"),
    }
    d["now"] = db.now_iso()
    return d


@app.get("/api/esp32_log")
def api_esp32_log():
    """Ultimas linhas de log do firmware (LU6JMF-10) recebidas por UDP.

    Buffer em memoria (ver esp32_log_buffer acima) - zera a cada reinicio
    do dashboard, nao e persistido em disco. So tem conteudo se o rádio
    estiver rodando uma build com o hook de log por UDP (2.1.3-netlog+).
    """
    return {"lines": list(esp32_log_buffer)}


@app.get("/api/version")
def api_version():
    return {"app": APP_NAME, "version": APP_VERSION, "github_repo": GITHUB_REPO}


def _settings_view(cfg):
    """Só os campos editáveis pela tela de Configurações (sem caminho de banco etc)."""
    lf = cfg.get("local_feed", {}) or {}
    ai = cfg.get("aprs_is", {}) or {}
    msg = cfg.get("messaging", {}) or {}
    tx = msg.get("tx", {}) or {}
    return {
        "digi_callsign": cfg.get("digi", {}).get("callsign", ""),
        "digi_lat": cfg.get("digi", {}).get("lat"),
        "digi_lon": cfg.get("digi", {}).get("lon"),
        "local_feed_enabled": bool(lf.get("enabled")),
        "local_feed_host": lf.get("host", "") or "",
        "local_feed_port": lf.get("port"),
        "aprs_is_enabled": bool(ai.get("enabled", True)),
        "aprs_is_filter": ai.get("filter", "") or "",
        "aprs_is_radius_km": ai.get("radius_km", 20),
        "messaging_my_callsign": msg.get("my_callsign", "") or "",
        "messaging_my_ssid": msg.get("my_ssid", 0),
        "messaging_tx_host": tx.get("host", "") or "",
        "messaging_tx_port": tx.get("port"),
        "messaging_path": msg.get("path", "WIDE1-1,WIDE2-1"),
    }


@app.get("/api/settings")
def api_get_settings():
    return _settings_view(config)


@app.post("/api/detect_position")
def api_detect_position(payload: dict = Body(...)):
    """
    Conecta rapidinho na porta KISS informada e tenta achar sozinho o
    beacon de posição do próprio digi, pra preencher lat/lon sem o usuário
    ter que descobrir e digitar manualmente.
    """
    from aprs_client import detect_position

    host = (payload.get("host") or "").strip()
    callsign = (payload.get("callsign") or "").strip().upper()
    if not host or not callsign:
        raise HTTPException(400, "Informe o indicativo e o IP do digi.")
    try:
        port = int(payload.get("port"))
    except (TypeError, ValueError):
        raise HTTPException(400, "Porta inválida.")

    result = detect_position(host, port, callsign, timeout=20)
    if not result:
        raise HTTPException(
            408,
            "Não recebi nenhum pacote de posição desse indicativo em 20s. "
            "O digi pode não estar enviando beacon próprio — preencha manualmente.",
        )
    if "error" in result:
        raise HTTPException(502, f"Erro conectando no digi: {result['error']}")
    return result


@app.post("/api/settings")
def api_save_settings(payload: dict = Body(...)):
    global config

    def s(key, default=""):
        v = payload.get(key, default)
        return v.strip() if isinstance(v, str) else v

    def port_or_none(v):
        if v in (None, "", "null"):
            return None
        try:
            return int(v)
        except (TypeError, ValueError):
            raise HTTPException(400, f"Porta inválida: {v!r}")

    new_config = dict(config)
    new_config["digi"] = {
        "callsign": s("digi_callsign", config.get("digi", {}).get("callsign", "")).upper(),
        "lat": float(payload.get("digi_lat") or 0),
        "lon": float(payload.get("digi_lon") or 0),
    }
    local_host = s("local_feed_host")
    local_port = port_or_none(payload.get("local_feed_port"))
    new_config["local_feed"] = {
        "enabled": bool(payload.get("local_feed_enabled")) and bool(local_host) and bool(local_port),
        "host": local_host,
        "port": local_port,
    }
    digi_call = new_config["digi"]["callsign"]
    digi_lat = new_config["digi"]["lat"]
    digi_lon = new_config["digi"]["lon"]
    try:
        radius_km = int(payload.get("aprs_is_radius_km") or 20)
    except (TypeError, ValueError):
        radius_km = 20
    # b/CALL* sempre garante ver a confirmação de alcance do próprio digi
    # (usada no ranking DX). r/lat/lon/raio, somado com um espaço, é "OU" no
    # protocolo APRS-IS — soma tráfego regional de outras estações também,
    # só quando já temos a posição do digi (senão não tem centro pro raio).
    # Equivalente ao "Server Filter" da aba IGATE do próprio digi, só que
    # essa é a conexão do DASHBOARD com a rede — independente da dele.
    default_filter = f"b/{digi_call}*" if digi_call else ""
    if digi_lat and digi_lon:
        default_filter = (default_filter + f" r/{digi_lat}/{digi_lon}/{radius_km}").strip()
    aprs_filter = s("aprs_is_filter") or default_filter
    new_config["aprs_is"] = {
        **config.get("aprs_is", {}),
        "enabled": bool(payload.get("aprs_is_enabled", True)),
        "filter": aprs_filter,
        "radius_km": radius_km,
    }
    tx_host = s("messaging_tx_host")
    tx_port = port_or_none(payload.get("messaging_tx_port"))
    new_config["messaging"] = {
        "my_callsign": s("messaging_my_callsign").upper(),
        "my_ssid": int(payload.get("messaging_my_ssid") or 0),
        "tx": {"host": tx_host, "port": tx_port},
        # 2.0.0: caminho das mensagens/BLN/objetos (como o "Path" da aba MSG do firmware)
        "path": (payload.get("messaging_path") if payload.get("messaging_path") is not None
                 else config.get("messaging", {}).get("path", "WIDE1-1,WIDE2-1")).strip().upper(),
    }

    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        yaml.safe_dump(new_config, f, allow_unicode=True, sort_keys=False)

    config = new_config

    feeds = getattr(app.state, "feeds", None)
    if feeds:
        feeds.stop()
    new_feeds = AprsFeeds(config)
    new_feeds.start()
    app.state.feeds = new_feeds
    log.info("Configurações salvas e feeds reiniciados para %s", config["digi"]["callsign"])

    return {"ok": True, "settings": _settings_view(config)}


@app.get("/api/last_heard")
def api_last_heard(
    direction: str | None = Query(None),
    page: int = Query(1, ge=1, le=50),
    page_size: int = Query(50, ge=1, le=50),
):
    """Pacotes mais recentes, paginado — igual ao painel LAST HEARD do firmware do digi.
    2.0.0: até 50 páginas (a tela usa páginas pequenas de 10)."""
    total = db.recent_count(direction=direction)
    rows = db.recent(direction=direction, page=page, page_size=page_size)
    pages = max(1, min(50, -(-total // page_size)))
    return {"rows": rows, "page": page, "page_size": page_size, "total": total, "pages": pages}


@app.get("/api/stats/summary")
def api_summary():
    return db.summary()


@app.get("/api/stats/timeseries")
def api_timeseries(direction: str | None = Query(None), days: int = Query(30, ge=1, le=365)):
    return db.timeseries(direction=direction, days=days)


@app.get("/api/rankings/most_heard")
def api_most_heard(direction: str | None = Query(None), limit: int = Query(20, ge=1, le=200)):
    return db.most_heard(direction=direction, limit=limit)


@app.get("/api/rankings/dx")
def api_dx(direction: str | None = Query(None), limit: int = Query(20, ge=1, le=200)):
    return db.dx_ranking(direction=direction, limit=limit)


@app.get("/api/search")
def api_search(
    q: str | None = Query(None),
    direction: str | None = Query(None),
    via: str | None = Query(None),
    date_from: str | None = Query(None),
    date_to: str | None = Query(None),
    limit: int = Query(200, ge=1, le=2000),
):
    return db.search(q=q, direction=direction, via=via, date_from=date_from, date_to=date_to, limit=limit)


@app.get("/api/history/dates")
def api_history_dates():
    return db.available_dates()


@app.get("/api/history/{date}")
def api_history_date(date: str):
    return db.history_by_date(date)


@app.get("/api/links/{station}")
def api_links(station: str):
    """Links prontos pra QRZ.com e aprs.fi, iguais aos usados no LAST HEARD do firmware."""
    base_call = station.split("-")[0].upper()
    return {
        "qrz": f"https://www.qrz.com/db/{base_call}",
        "aprsfi": f"https://aprs.fi/{station.upper()}",
    }


@app.get("/api/messages")
def api_messages(limit: int = Query(100, ge=1, le=500)):
    return db.list_messages(limit=limit)


@app.post("/api/messages/send")
def api_send_message(payload: dict = Body(...)):
    to_call = (payload.get("to") or "").strip().upper()
    text = (payload.get("text") or "").strip()
    if not to_call or not text:
        raise HTTPException(400, "Informe 'to' (indicativo) e 'text' (mensagem).")
    if len(text) > 60:
        raise HTTPException(400, "Mensagem muito longa (máx. ~60 caracteres, padrão APRS).")

    feeds = getattr(app.state, "feeds", None)
    sender = feeds.make_message_sender() if feeds else None
    if not sender:
        raise HTTPException(
            409,
            "Porta de TX não configurada em config.yaml (messaging.tx.host / messaging.tx.port).",
        )
    try:
        msgid = sender.send(to_call, text)
    except Exception as e:
        raise HTTPException(502, f"Falha ao enviar: {e}")

    from_display = f"{sender.my_callsign}-{sender.my_ssid}" if sender.my_ssid else sender.my_callsign
    db.insert_message(to_station=to_call, from_station=from_display, text=text, msgid=msgid)
    return {"ok": True, "to": to_call, "text": text, "msgid": msgid}


# --- Fase 2: BLN Alerts/News + Objects (mesma estrutura/lógica do firmware,
# enviado por aqui pela porta de TX) -----------------------------------------
@app.get("/api/msg_tab")
def api_get_msg_tab():
    return config.get("msg_tab", {"bln": [], "objects": []})


@app.post("/api/msg_tab")
def api_save_msg_tab(payload: dict = Body(...)):
    bln_in = payload.get("bln")
    obj_in = payload.get("objects")
    if not isinstance(bln_in, list) or len(bln_in) != 9:
        raise HTTPException(400, "'bln' precisa ser uma lista com 9 posições (BLN1-4 Alerts + NEWS5-9).")
    if not isinstance(obj_in, list) or len(obj_in) != 4:
        raise HTTPException(400, "'objects' precisa ser uma lista com 4 posições (Object1-4).")

    msg_tab = config.setdefault("msg_tab", {"bln": [], "objects": []})
    bln_out = []
    for bi, incoming in enumerate(bln_in):
        prev = msg_tab["bln"][bi] if bi < len(msg_tab.get("bln", [])) else {}
        was_enabled = bool(prev.get("enabled"))
        active_for = _safe_int(incoming.get("active_for"), 0)
        if active_for not in (24, 36, 48, 72):
            active_for = 72  # 2.0.0: igual ao firmware 2.3.2-lite (vazio/inválido = 72 h)
        slot = {
            "enabled": bool(incoming.get("enabled")),
            "text": str(incoming.get("text") or "")[:67],
            "interval": _safe_int(incoming.get("interval"), 1800),
            "limit": _safe_int(incoming.get("limit"), 0),
            "active_for": active_for,
            "started_at": int(prev.get("started_at") or 0),
            "sent": int(prev.get("sent") or 0),
        }
        # 2.0.0: como no firmware - ligar, ou mudar texto/intervalo/limite/prazo de um
        # boletim ligado, começa uma campanha nova (TX1 na hora, contador e prazo do zero).
        # Desligado = sem campanha.
        changed = (
            slot["text"] != (prev.get("text") or "")
            or slot["interval"] != _safe_int(prev.get("interval"), 1800)
            or slot["limit"] != _safe_int(prev.get("limit"), 0)
            or slot["active_for"] != (_safe_int(prev.get("active_for"), 0) if _safe_int(prev.get("active_for"), 0) in (24, 36, 48, 72) else 72)
        )
        if not slot["enabled"] or not was_enabled or changed:
            slot["started_at"] = 0
            slot["sent"] = 0
        bln_out.append(slot)
    msg_tab["bln"] = bln_out

    obj_out = []
    for oi, incoming in enumerate(obj_in):
        prev = msg_tab["objects"][oi] if oi < len(msg_tab.get("objects", [])) else {}
        was_enabled = bool(prev.get("enabled"))
        slot = {
            "enabled": bool(incoming.get("enabled")),
            "name": str(incoming.get("name") or "")[:9],
            "lat": float(incoming.get("lat") or 0.0),
            "lon": float(incoming.get("lon") or 0.0),
            "table": str(incoming.get("table") or "/")[:1],
            "symbol": str(incoming.get("symbol") or "r")[:1],
            "text": str(incoming.get("text") or "")[:43],
            "mode": _safe_int(incoming.get("mode"), 0),
            "interval": _safe_int(incoming.get("interval"), 900),
            "limit": _safe_int(incoming.get("limit"), 0),
            "active_for": _safe_int(incoming.get("active_for"), 0),
            "permanent": bool(incoming.get("permanent")),
            "sent": 0 if (not was_enabled and incoming.get("enabled")) else int(prev.get("sent") or 0),
        }
        obj_out.append(slot)
    msg_tab["objects"] = obj_out

    _save_config_to_disk()
    return {"ok": True, "msg_tab": msg_tab}


if os.path.isdir(os.path.join(BASE_DIR, "static")):
    app.mount("/static", StaticFiles(directory=os.path.join(BASE_DIR, "static")), name="static")


def _port_in_use(port):
    """Tem alguém escutando nessa porta? Testa conectando (e não só tentando
    o bind): no macOS o bind em 127.0.0.1 passa mesmo com outro programa
    escutando em 0.0.0.0 na mesma porta - foi isso que fazia o teste antigo
    achar a 8080 "livre" e o uvicorn falhar com "address already in use"."""
    import socket as _socket

    try:
        with _socket.create_connection(("127.0.0.1", port), timeout=0.3):
            return True
    except OSError:
        return False


def find_running_instance(preferred_port, tries=15):
    """2.0.0: se o APRS Plus JÁ está aberto (em alguma das portas que ele
    usaria), devolve essa porta - quem chamou só abre o navegador nela em vez
    de subir uma segunda cópia (duas cópias mandariam BLN/objetos em dobro e
    abririam duas conexões com a placa)."""
    import json as _json
    import urllib.request as _ur

    for port in range(preferred_port, preferred_port + tries):
        if not _port_in_use(port):
            continue
        try:
            with _ur.urlopen(f"http://127.0.0.1:{port}/api/version", timeout=1) as r:
                info = _json.loads(r.read().decode("utf-8", "replace"))
            if info.get("app") == APP_NAME:
                return port
        except Exception:
            continue
    return None


def find_free_port(host, preferred_port, tries=15):
    """Se a porta preferida já estiver em uso por outro programa (Tomcat,
    outro servidor de dev, etc — 8080 é bem disputada), tenta as próximas
    (preferred, preferred+1, ...) até achar uma livre, em vez de simplesmente
    falhar ao abrir."""
    import socket as _socket

    bind_host = host or "0.0.0.0"  # testa no MESMO endereço que o uvicorn vai usar
    for port in range(preferred_port, preferred_port + tries):
        if _port_in_use(port):
            continue
        with _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM) as s:
            s.setsockopt(_socket.SOL_SOCKET, _socket.SO_REUSEADDR, 1)
            try:
                s.bind((bind_host, port))
                return port
            except OSError:
                continue
    return preferred_port  # nenhuma livre encontrada — deixa o uvicorn dar o erro real


if __name__ == "__main__":
    import uvicorn

    web = config.get("web", {})
    host = web.get("host", "0.0.0.0")
    preferred_port = web.get("port", 8080)
    running = find_running_instance(preferred_port)
    if running:
        log.warning("O APRS Plus já está aberto em http://127.0.0.1:%s — não vou abrir outro.", running)
        sys.exit(0)
    port = find_free_port(host, preferred_port)
    if port != preferred_port:
        log.warning("Porta %s ocupada por outro programa — usando %s no lugar.", preferred_port, port)
    uvicorn.run("app:app", host=host, port=port, reload=False)
