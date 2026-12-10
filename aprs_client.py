"""
Clientes TCP/IP que alimentam o dashboard com pacotes APRS reais.

Três canais, porque cada um faz um trabalho diferente:

- RX LOCAL (inbound): conecta direto na porta TCP KISS do digi na rede local
  (confirmado com o hardware real do LU6JMF-10 — ESP32APRS_CDU expõe KISS
  binário nas portas 8001/8002, sem senha). Cada frame é um pacote AX.25 que
  o digi ouviu de verdade por RF -> "quem o digi ouviu", com o path original
  (dá pra ver se veio DIRETO da estação ou REPETIDO por outro digipeater).

- APRS-IS público (outbound): só a rede ampla (outros iGates) sabe dizer
  quem ouviu o SEU digi por RF — não tem como descobrir isso só localmente.
  Esse canal fala o protocolo texto padrão APRS-IS (login + linhas TNC2).

- TX LOCAL (envio de mensagem): conecta numa porta KISS separada (pode ser
  a mesma porta da RX ou outra, dependendo de como você configurar o digi)
  só quando precisa mandar uma mensagem — abre, manda o frame, fecha.
  Formato confirmado em teste real: ":ENDERECO  :texto{msgid" (não um
  pacote de status/posição solto — isso não é reconhecido como mensagem).
"""
import logging
import random
import socket
import threading
import time

import aprslib

import db

log = logging.getLogger("aprs_client")

EARTH_RADIUS_KM = 6371.0088

FEND = 0xC0
FESC = 0xDB
TFEND = 0xDC
TFESC = 0xDD


def haversine_km(lat1, lon1, lat2, lon2):
    from math import radians, sin, cos, sqrt, atan2

    dlat = radians(lat2 - lat1)
    dlon = radians(lon2 - lon1)
    a = sin(dlat / 2) ** 2 + cos(radians(lat1)) * cos(radians(lat2)) * sin(dlon / 2) ** 2
    return EARTH_RADIUS_KM * 2 * atan2(sqrt(a), sqrt(1 - a))



# q-constructs que realmente significam "um iGate de verdade gateou isso do
# RF pra internet" (qAR = client verificado, qAo = terceiro formato). qAC
# ("login direto no servidor") e variantes de servidor NÃO confirmam que
# alguém ouviu por rádio — é comum aparecer até no próprio uplink do digi.
_REAL_GATE_QCONSTRUCTS = {"QAR", "QAO"}

# Nomes que aparecem no caminho mas são infraestrutura da rede (servidores
# Tier-2, roteamento interno), não estações de rádio de verdade.
_INFRA_PREFIXES = ("TCPIP", "TCPXX", "APRS", "GATE", "SERVER", "NOCALL", "N0CALL", "T2", "3RD")


def looks_like_real_station(call: str) -> bool:
    call = (call or "").split("-")[0].upper().strip()
    if not call or len(call) < 3:
        return False
    return not any(call.startswith(p) for p in _INFRA_PREFIXES)


def extract_gate(path_list):
    """Acha o callsign do iGate que colocou o pacote na internet (após o
    q-construct) — só quando o q-construct indica um gate de verdade."""
    for i, hop in enumerate(path_list):
        h = hop.upper()
        if h.startswith("QA") and i + 1 < len(path_list):
            if h not in _REAL_GATE_QCONSTRUCTS:
                return None
            gate = path_list[i + 1].split("*")[0].upper()
            return gate if looks_like_real_station(gate) else None
    return None


def classify_via(path_list):
    """
    Classifica um pacote INBOUND como 'direto' (ouvido direto da estação
    origem, sem nenhum digipeater no meio) ou 'repetido' (algum digipeater
    real -- não um alias WIDEn-N não consumido -- já tinha repetido o
    pacote antes de chegar no nosso digi).
    """
    if not path_list:
        return "direto"
    for hop in path_list:
        used = hop.endswith("*")
        base = hop.rstrip("*").upper()
        is_generic_alias = base.startswith("WIDE") or base.startswith("TRACE") or base.startswith("RELAY")
        if used and not is_generic_alias:
            return "repetido"
    return "direto"


# --------------------------------------------------------------------------
# KISS / AX.25 — decodificação (RX) e codificação (TX)
# --------------------------------------------------------------------------

def kiss_escape(data: bytes) -> bytes:
    out = bytearray()
    for b in data:
        if b == FEND:
            out += bytes([FESC, TFEND])
        elif b == FESC:
            out += bytes([FESC, TFESC])
        else:
            out.append(b)
    return bytes(out)


def kiss_unescape(data: bytes) -> bytes:
    out = bytearray()
    i = 0
    while i < len(data):
        b = data[i]
        if b == FESC and i + 1 < len(data):
            nxt = data[i + 1]
            if nxt == TFEND:
                out.append(FEND)
                i += 2
                continue
            elif nxt == TFESC:
                out.append(FESC)
                i += 2
                continue
        out.append(b)
        i += 1
    return bytes(out)


def encode_callsign(callsign: str, ssid: int, last: bool) -> bytes:
    call = callsign.upper().strip()[:6].ljust(6)
    addr = bytearray(ord(ch) << 1 for ch in call)
    ssid_byte = 0b01100000 | ((ssid & 0x0F) << 1) | (1 if last else 0)
    addr.append(ssid_byte)
    return bytes(addr)


def build_kiss_frame(ax25_payload: bytes, port: int = 0) -> bytes:
    kiss_cmd = bytes([(port & 0x0F) << 4])
    escaped = kiss_escape(kiss_cmd + ax25_payload)
    return bytes([FEND]) + escaped + bytes([FEND])


def decode_ax25_to_tnc2(frame: bytes):
    """
    Decodifica um frame AX.25 UI cru (já sem o byte de comando KISS) pro
    formato texto TNC2 ("ORIGEM>DEST,PATH:info") que o resto do pipeline
    (aprslib) já sabe processar. Retorna None se não parecer um frame válido.
    """
    if len(frame) < 15:
        return None
    try:
        addrs = []
        pos = 0
        while pos + 7 <= len(frame):
            addr_bytes = frame[pos:pos + 7]
            call = "".join(chr(b >> 1) for b in addr_bytes[:6]).strip()
            ssid_byte = addr_bytes[6]
            ssid = (ssid_byte >> 1) & 0x0F
            used = bool(ssid_byte & 0x80)
            last = bool(ssid_byte & 0x01)
            full = f"{call}-{ssid}" if ssid else call
            addrs.append((full, used))
            pos += 7
            if last:
                break
        else:
            return None  # nunca achou o bit 'last' -> frame corrompido

        if len(addrs) < 2:
            return None

        dest = addrs[0][0]
        src = addrs[1][0]
        path_hops = []
        for call, used in addrs[2:]:
            path_hops.append(call + ("*" if used else ""))

        if pos + 2 > len(frame):
            return None
        control = frame[pos]
        pid = frame[pos + 1]
        if control != 0x03:
            return None  # só nos interessam frames UI
        info = frame[pos + 2:]

        path_str = ",".join(path_hops)
        header = f"{src}>{dest}" + (f",{path_str}" if path_str else "")
        info_str = info.decode("utf-8", errors="replace")
        return f"{header}:{info_str}", path_hops
    except Exception:
        return None


class _KissLocalFeed(threading.Thread):
    """Conecta na porta TCP KISS do digi (rede local) e decodifica cada frame RX real."""

    def __init__(self, name, host, port, on_tnc2):
        super().__init__(daemon=True, name=name)
        self.host = host
        self.port = port
        self.on_tnc2 = on_tnc2
        self._stop = threading.Event()
        self.connected = False  # 2.0.1: para os avisos "conecte por TCP KISS"

    def stop(self):
        self._stop.set()

    def run(self):
        backoff = 5
        while not self._stop.is_set():
            try:
                log.info("[%s] conectando (KISS) em %s:%s ...", self.name, self.host, self.port)
                with socket.create_connection((self.host, self.port), timeout=30) as sock:
                    sock.settimeout(60)
                    log.info("[%s] conectado", self.name)
                    self.connected = True
                    backoff = 5
                    buf = bytearray()
                    while not self._stop.is_set():
                        chunk = sock.recv(4096)
                        if not chunk:
                            raise ConnectionError("conexão fechada pelo servidor")
                        buf += chunk
                        while FEND in buf:
                            first = buf.find(FEND)
                            second = buf.find(FEND, first + 1)
                            if second == -1:
                                break
                            raw = bytes(buf[first + 1:second])
                            del buf[:second + 1]
                            if len(raw) < 2:
                                continue
                            unescaped = kiss_unescape(raw)
                            cmd = unescaped[0] & 0x0F
                            if cmd != 0x00:
                                continue  # só nos interessam frames de dados
                            ax25 = unescaped[1:]
                            try:
                                self.on_tnc2(ax25)
                            except Exception:
                                log.exception("[%s] erro processando frame KISS", self.name)
            except Exception as e:
                self.connected = False
                log.warning("[%s] desconectado (%s), tentando de novo em %ss", self.name, e, backoff)
                time.sleep(backoff)
                backoff = min(backoff * 2, 120)


class _AprsIsFeed(threading.Thread):
    """Conexão TCP com a rede pública APRS-IS (protocolo texto, com login)."""

    def __init__(self, name, host, port, login_callsign, passcode, on_line, aprs_filter=None):
        super().__init__(daemon=True, name=name)
        self.host = host
        self.port = port
        self.login_callsign = login_callsign
        self.passcode = passcode
        self.aprs_filter = aprs_filter
        self.on_line = on_line
        self._stop = threading.Event()

    def stop(self):
        self._stop.set()

    def run(self):
        backoff = 5
        while not self._stop.is_set():
            try:
                log.info("[%s] conectando em %s:%s ...", self.name, self.host, self.port)
                with socket.create_connection((self.host, self.port), timeout=30) as sock:
                    sock.settimeout(60)
                    login = f"user {self.login_callsign} pass {self.passcode} vers PyAprsDash 1.0"
                    if self.aprs_filter:
                        login += f" filter {self.aprs_filter}"
                    login += "\r\n"
                    sock.sendall(login.encode("ascii", errors="ignore"))
                    log.info("[%s] conectado, login enviado", self.name)
                    backoff = 5
                    buf = b""
                    while not self._stop.is_set():
                        chunk = sock.recv(4096)
                        if not chunk:
                            raise ConnectionError("conexão fechada pelo servidor")
                        buf += chunk
                        while b"\r\n" in buf or b"\n" in buf:
                            sep = b"\r\n" if b"\r\n" in buf else b"\n"
                            line, buf = buf.split(sep, 1)
                            line = line.decode("utf-8", errors="ignore").strip()
                            if not line or line.startswith("#"):
                                continue
                            try:
                                self.on_line(line)
                            except Exception:
                                log.exception("[%s] erro processando linha: %s", self.name, line)
            except Exception as e:
                log.warning("[%s] desconectado (%s), tentando de novo em %ss", self.name, e, backoff)
                time.sleep(backoff)
                backoff = min(backoff * 2, 120)


def format_aprs_latlon(lat: float, lon: float) -> str:
    """DDMM.hhN/DDDMM.hhW - mesma conta do firmware (DD_DDDDDtoDDMMSS): graus
    inteiros + minutos.centesimos, nunca minutos/segundos."""
    lat_ns = "N" if lat >= 0 else "S"
    lon_ew = "E" if lon >= 0 else "W"
    lat = abs(lat)
    lon = abs(lon)
    lat_dd = int(lat)
    lat_mm = (lat - lat_dd) * 60
    lon_dd = int(lon)
    lon_mm = (lon - lon_dd) * 60
    return f"{lat_dd:02d}{lat_mm:05.2f}{lat_ns}", f"{lon_dd:03d}{lon_mm:05.2f}{lon_ew}"


def parse_path(text):
    """2.0.0: caminho das mensagens/BLN/objetos, como o "Path" da aba MSG do
    firmware: "WIDE1-1,WIDE2-1", "RFONLY", "" (sem caminho)... None/ausente =
    WIDE1-1,WIDE2-1 (o que o APRS Plus sempre usou)."""
    if text is None:
        return None
    out = []
    for part in str(text).upper().replace(" ", "").split(","):
        if not part:
            continue
        call, _, ssid = part.partition("-")
        try:
            n = int(ssid) if ssid else 0
        except ValueError:
            n = 0
        if call and 0 <= n <= 15 and len(call) <= 6:
            out.append((call, n))
    return out[:8]


def aprs_timestamp() -> str:
    """DDHHMMz em UTC - mesmo formato que getTimeStamp() no firmware."""
    return time.strftime("%d%H%M", time.gmtime()) + "z"


class MessageSender:
    """Abre uma conexão curta na porta de TX e manda um pacote APRS (mensagem,
    boletim/BLN-News - mesmo formato, só muda o endereço - ou Object Report)."""

    # 2.0.0: mesmo TOCALL do firmware AR-APRS (APJMF1) - antes ia o genérico "APRS".
    TOCALL = "APJMF1"

    def __init__(self, host, port, my_callsign, my_ssid=0, path=None):
        self.host = host
        self.port = port
        self.my_callsign = my_callsign
        self.my_ssid = my_ssid
        # path: lista [(CALL, SSID), ...]; [] = sem caminho. None = padrão WIDE1-1,WIDE2-1.
        self.path = [("WIDE1", 1), ("WIDE2", 1)] if path is None else path

    def _send_info(self, info: bytes, dest_call: str = None) -> None:
        """Monta o quadro AX.25 (dest/src/path/control/pid/info), empacota em
        KISS e manda pela porta de TX. Reaproveitado por send()/send_object()
        - dest_call (TOCALL) é só identificador de software, não afeta se o
        pacote é reconhecido como mensagem/boletim/objeto (isso é o Data Type
        Identifier + endereço dentro do campo de informação)."""
        dest = encode_callsign(dest_call or self.TOCALL, 0, last=(len(self.path) == 0))
        src = encode_callsign(self.my_callsign, self.my_ssid, last=(len(self.path) == 0))
        frame = bytearray()
        frame += dest
        frame += src
        for idx, (pcall, pssid) in enumerate(self.path):
            frame += encode_callsign(pcall, pssid, last=(idx == len(self.path) - 1))
        frame.append(0x03)
        frame.append(0xF0)
        frame += info

        kiss_frame = build_kiss_frame(bytes(frame))
        with socket.create_connection((self.host, self.port), timeout=10) as sock:
            sock.sendall(kiss_frame)

    def send(self, to_call: str, text: str, with_id: bool = True) -> str:
        """Mensagem APRS de verdade (com ACK) OU boletim/News (endereço tipo
        "BLN1" ou "BLN5NEWS" - mesmo formato de pacote, o rádio que decide
        que é boletim pelo prefixo "BLN" do endereço, não por nada aqui)."""
        to_call = to_call.upper()
        if "-" in to_call:
            base, ssid_s = to_call.split("-", 1)
            addressee = f"{base}-{ssid_s}"
        else:
            addressee = to_call
        addressee_field = addressee.ljust(9)[:9]
        msgid = str(random.randint(1, 999))
        # Igual ao firmware 2.3.2-lite: tira '|', '~' e '{' do texto e corta em 67 caracteres.
        text = "".join(ch for ch in text if ch not in "|~{").strip()[:67]
        info = (f":{addressee_field}:{text}{{{msgid}" if with_id else f":{addressee_field}:{text}").encode("utf-8")
        self._send_info(info)
        log.info("Mensagem enviada: %s-%s -> %s: %r (msgid %s)", self.my_callsign, self.my_ssid, addressee, text, msgid)
        return msgid

    def send_object(self, name: str, lat: float, lon: float, table: str, symbol: str, comment: str) -> None:
        """Object Report (;NAME*TIMESTAMPlat/lonSYM+comment) - mesmo formato
        que sendAPRSObject() no firmware. name é só o rótulo no payload (não
        precisa bater com nenhum indicativo real); posição é a que você
        digitou, independente de onde o dashboard está rodando."""
        obj_name = (name or "").ljust(9)[:9]
        lat_str, lon_str = format_aprs_latlon(lat, lon)
        ts = aprs_timestamp()
        table_ch = (table or "/")[:1]
        symbol_ch = (symbol or "r")[:1]
        info = f";{obj_name}*{ts}{lat_str}{table_ch}{lon_str}{symbol_ch}{comment or ''}".encode("utf-8")
        self._send_info(info)
        log.info("Object enviado: %s @ %s,%s: %r", name, lat, lon, comment)


def detect_position(host, port, callsign, timeout=20):
    """
    Conecta rapidinho na porta KISS informada e escuta até achar um pacote
    de POSIÇÃO transmitido pelo próprio `callsign` (o beacon que o digi
    manda de si mesmo) — usado pelo botão "Detectar posição" da tela de
    Configurações, pra preencher lat/lon sem o usuário ter que digitar.
    Devolve {"lat", "lon", "source"} se achar, ou None se estourar o tempo
    sem ver nenhum beacon de posição desse indicativo.
    """
    callsign = (callsign or "").upper().strip()
    deadline = time.time() + timeout
    buf = bytearray()
    try:
        with socket.create_connection((host, port), timeout=10) as sock:
            sock.settimeout(2)
            while time.time() < deadline:
                try:
                    chunk = sock.recv(4096)
                except socket.timeout:
                    continue
                if not chunk:
                    break
                buf += chunk
                while FEND in buf:
                    first = buf.find(FEND)
                    second = buf.find(FEND, first + 1)
                    if second == -1:
                        break
                    raw = bytes(buf[first + 1:second])
                    del buf[:second + 1]
                    if len(raw) < 2:
                        continue
                    unescaped = kiss_unescape(raw)
                    if (unescaped[0] & 0x0F) != 0x00:
                        continue
                    decoded = decode_ax25_to_tnc2(unescaped[1:])
                    if not decoded:
                        continue
                    tnc2_line, _ = decoded
                    try:
                        packet = aprslib.parse(tnc2_line)
                    except (aprslib.ParseError, aprslib.UnknownFormat):
                        continue
                    src = (packet.get("from") or "").upper()
                    if callsign and src != callsign:
                        continue
                    lat = packet.get("latitude")
                    lon = packet.get("longitude")
                    if lat is not None and lon is not None:
                        return {"lat": lat, "lon": lon, "source": src}
    except OSError as e:
        return {"error": str(e)}
    return None


class AprsFeeds:
    def __init__(self, config):
        self.config = config
        self.digi_call = config["digi"]["callsign"].upper()
        self.digi_lat = config["digi"]["lat"]
        self.digi_lon = config["digi"]["lon"]
        self.my_callsign = config.get("messaging", {}).get("my_callsign", self.digi_call.split("-")[0])
        self._threads = []
        self._kiss = None
        # 2.0.1: resumo da região (só para o Mapa), juntado em memória e gravado a cada REGION_FLUSH_S.
        self._reg_lock = threading.Lock()
        self._reg_pos, self._reg_links = {}, {}

    @property
    def kiss_connected(self) -> bool:
        return bool(self._kiss and self._kiss.connected)

    REGION_FLUSH_S = 30

    def _is_login(self, ai) -> str:
        """2.0.1: os servidores aprsc recusam o login N0CALL/NOCALL ("Login by user
        not allowed") e não mandam nada. Nesse caso entra com o indicativo da
        estação, sem senha (pass -1 = só recebe, nunca transmite na rede)."""
        call = (ai.get("login_callsign") or "").strip().upper()
        if not call or call in ("N0CALL", "NOCALL"):
            call = self.digi_call.split("-")[0] or "N0CALL"
        return call

    def _handle_region(self, line):
        """Pacote da região (filtro de raio grande do APRS-IS). NÃO vai para sightings:
        guarda só a última posição/PHG/caminho e "quem ouviu direto" por dia."""
        try:
            packet = aprslib.parse(line)
        except (aprslib.ParseError, aprslib.UnknownFormat):
            return
        src = (packet.get("from") or "").upper()
        if not src or not looks_like_real_station(src):
            return
        path = ",".join(p.upper() for p in packet.get("path", []))
        ts = db.now_iso()
        heard_by = db.first_heard_by(path)
        lat, lon = packet.get("latitude"), packet.get("longitude")
        with self._reg_lock:
            if lat is not None and lon is not None:
                old = self._reg_pos.get(src)
                phg = db._phg_of(line) or (old[2] if old else None)
                self._reg_pos[src] = (lat, lon, phg, path, ts)
            if heard_by:
                key = (ts[:10], heard_by.upper(), src)
                n, _ = self._reg_links.get(key, (0, ts))
                self._reg_links[key] = (n + 1, ts)

    def _region_loop(self, stop):
        last_prune = 0
        while not stop.wait(self.REGION_FLUSH_S):
            with self._reg_lock:
                pos, links = self._reg_pos, self._reg_links
                self._reg_pos, self._reg_links = {}, {}
            try:
                db.region_flush(pos, links)
                if time.time() - last_prune > 6 * 3600:
                    db.region_prune()
                    last_prune = time.time()
            except Exception:
                log.exception("[region] erro gravando o resumo da região")

    def _handle_line(self, direction, line):
        try:
            packet = aprslib.parse(line)
        except (aprslib.ParseError, aprslib.UnknownFormat):
            return

        src = packet.get("from", "").upper()
        path_list = [p.upper() for p in packet.get("path", [])]
        lat = packet.get("latitude")
        lon = packet.get("longitude")

        if lat is not None and lon is not None:
            db.update_position(src, lat, lon)

        # Mensagem endereçada a nós? Ver se é um ACK pendente.
        # aprslib usa 'response'/'msgNo' pra ACK (":ENDERECO:ackNNN"), e
        # 'message_text'/'msgNo' pra mensagem de texto normal.
        if packet.get("format") == "message":
            to_call = (packet.get("addresse") or packet.get("to") or "").upper().strip()
            is_ack = packet.get("response") == "ack"
            msgid = str(packet.get("msgNo") or "").strip()
            if is_ack and to_call and to_call.split("-")[0] == self.my_callsign.split("-")[0] and msgid:
                db.mark_message_acked(acker_station=src, msgid=msgid)
            elif not is_ack and to_call and to_call.split("-")[0] == self.my_callsign.split("-")[0]:
                # Mensagem de texto de verdade (não ack) endereçada a nós —
                # registra como recebida, senão nunca aparecia na lista.
                text = packet.get("message_text", "")
                db.insert_received_message(from_station=src, to_station=to_call, text=text, msgid=msgid)

        via = None
        if direction == "inbound":
            if src == self.digi_call:
                return  # é o próprio digi transmitindo, não é "algo que ele ouviu"
            station = src
            via = classify_via(path_list)
            pos = (lat, lon) if lat is not None else db.get_position(station)
        else:  # outbound: tudo que chega pela rede pública (APRS-IS)
            if src == self.digi_call:
                # o PRÓPRIO digi visto por outro iGate — confirma até onde o
                # sinal dele chegou. Isso é o que alimenta o ranking DX.
                gate = extract_gate(path_list)
                if not gate or gate == self.digi_call:
                    return
                station = gate
                via = "rede (confirma alcance)"
                pos = db.get_position(gate)
            else:
                # tráfego regional: outras estações vistas na rede, sem
                # relação com o seu digi. Só aparece se o filtro do APRS-IS
                # estiver aberto além do seu indicativo (raio configurado em
                # Configurações). Entra no "Últimas estações escutadas" pra
                # dar volume de teste, mas NÃO conta pro ranking DX — aquele
                # continua sendo só "quem ouviu meu digi de verdade".
                if not looks_like_real_station(src):
                    return  # servidor/infra da rede, não é uma estação de verdade
                station = src
                via = "rede (regional)"
                pos = (lat, lon) if lat is not None else db.get_position(src)

        distance = None
        plat = plon = None
        if pos and pos[0] is not None and pos[1] is not None:
            plat, plon = pos
            distance = haversine_km(self.digi_lat, self.digi_lon, plat, plon)

        db.insert_sighting(
            direction=direction,
            station=station,
            distance_km=distance,
            lat=plat,
            lon=plon,
            path=",".join(path_list),
            via=via,
            raw=line,
        )

    def _handle_kiss_frame(self, ax25_bytes):
        decoded = decode_ax25_to_tnc2(ax25_bytes)
        if not decoded:
            return
        tnc2_line, _path_hops = decoded
        self._handle_line("inbound", tnc2_line)

    def start(self):
        cfg = self.config
        lf = cfg.get("local_feed", {})
        if lf.get("enabled"):
            t = _KissLocalFeed(
                "inbound-kiss-local",
                lf["host"],
                lf["port"],
                on_tnc2=self._handle_kiss_frame,
            )
            t.start()
            self._threads.append(t)
            self._kiss = t
        else:
            log.warning("local_feed desabilitado no config.yaml — sem captura inbound em tempo real")

        ai = cfg.get("aprs_is", {})
        if ai.get("enabled"):
            t = _AprsIsFeed(
                "outbound-aprsis",
                ai["host"],
                ai["port"],
                self._is_login(ai),
                ai.get("passcode", "-1"),
                aprs_filter=ai.get("filter"),
                on_line=lambda line: self._handle_line("outbound", line),
            )
            t.start()
            self._threads.append(t)
            # 2.0.1: segunda conexão, só leitura, com o raio da região (padrão 400 km).
            # O que chega por ela fica à parte (ver _handle_region), só para o Mapa.
            region_km = int(ai.get("region_km", 400) or 0)
            if region_km > 0 and self.digi_lat and self.digi_lon:
                rt = _AprsIsFeed(
                    "region-aprsis",
                    ai["host"],
                    ai["port"],
                    # login próprio (ex.: LU6JMF-RG) para não brigar com a conexão principal
                    (self._is_login(ai).split("-")[0] + "-RG")[:9],
                    "-1",  # só recebe
                    aprs_filter=f"r/{self.digi_lat}/{self.digi_lon}/{region_km}",
                    on_line=self._handle_region,
                )
                rt.start()
                self._threads.append(rt)
                self._reg_stop = threading.Event()
                threading.Thread(target=self._region_loop, args=(self._reg_stop,), daemon=True, name="region-flush").start()
        else:
            log.warning("aprs_is desabilitado no config.yaml — sem captura outbound")

    def stop(self):
        for t in self._threads:
            t.stop()
        if getattr(self, "_reg_stop", None):
            self._reg_stop.set()

    def make_message_sender(self):
        msg_cfg = self.config.get("messaging", {})
        tx = msg_cfg.get("tx", {})
        if not tx.get("host") or not tx.get("port"):
            return None
        return MessageSender(
            host=tx["host"],
            port=tx["port"],
            my_callsign=msg_cfg.get("my_callsign", self.digi_call.split("-")[0]),
            my_ssid=msg_cfg.get("my_ssid", 0),
            path=parse_path(msg_cfg.get("path")),
        )


class MsgScheduler(threading.Thread):
    """Fase 2: espelha a lógica da aba MSG do firmware (BLN Alerts, BLN News
    e Objects) aqui no dashboard, mandando pela mesma porta de TX usada pelo
    Chat Message. Config vem de config["msg_tab"] (bln: lista de 9 slots -
    bi 0-3 = Alerts BLN1-4, bi 4-8 = News BLN5-BLN9 no ar / rótulo NEWS5-9;
    objects: lista de 4 slots Object1-4) - mesmos nomes de campo em ambos os
    lados pra facilitar comparação com main.cpp/webservice.cpp do firmware.

    2.0.0: BLN/NEWS guardam o início da campanha e o total enviado no config
    (como o firmware 2.3.2-lite); só a próxima marca fica em memória e é
    reconstruída ao reabrir. Objects continuam só em memória, igual ao firmware.
    """

    ALERT_OPTS = (300, 600, 900, 1800, 3600)  # 5/10/15/30/60 min - Alerts e News usam o mesmo dropdown
    OBJ_FIXED_OPTS = (900, 1800, 3600)  # 15/30/60 min
    ACTIVE_FOR_OPTS = (24, 36, 48, 72)

    def __init__(self, config, make_sender):
        super().__init__(name="msg-scheduler", daemon=True)
        self.config = config  # dict; msg_tab sub-dict é mutado in place (enabled/sent)
        self.make_sender = make_sender  # callable() -> MessageSender | None
        self.on_change = None  # callable(), chamado só quando enabled vira False (auto-disable) p/ persistir
        self._stop_evt = threading.Event()
        self._bln_next_stage = [0] * 9
        self._bln_next_epoch = [0] * 9
        self._obj_activated_at = [0.0] * 4
        self._obj_next_send = [0.0] * 4

    def stop(self):
        self._stop_evt.set()

    def run(self):
        while not self._stop_evt.is_set():
            try:
                self._tick()
            except Exception:
                log.exception("MsgScheduler: erro no ciclo, continuando")
            self._stop_evt.wait(1.0)

    @staticmethod
    def bln_label(bi: int) -> str:
        """Endereço real transmitido no ar - igual ao firmware 2.3.2-lite:
        BLN1..BLN9 (NEWS também vai como BLN5..BLN9; antes ia BLN5NEWS)."""
        return f"BLN{bi + 1}"

    @staticmethod
    def bln_ui_label(bi: int) -> str:
        """Rótulo só de exibição na UI - NEWS5-NEWS9, igual a tela do firmware."""
        return f"BLN{bi + 1}" if bi < 4 else f"NEWS{bi + 1}"

    def _tick(self):
        now = time.time()
        msg_tab = self.config.get("msg_tab") or {}
        for bi, slot in enumerate(msg_tab.get("bln") or []):
            if bi > 8:
                break
            self._tick_bln(bi, slot, now)
        for oi, slot in enumerate(msg_tab.get("objects") or []):
            if oi > 3:
                break
            self._tick_object(oi, slot, now)

    # 2.0.0: campanha de BLN/NEWS igual ao firmware 2.3.2-lite (main.cpp, "Bulletin Process"):
    # - o início (started_at) e o total enviado (sent) ficam GRAVADOS no config.yaml, então
    #   fechar/abrir o APRS Plus não recomeça a campanha nem zera o "Ativo por";
    # - BLN1-4: 0, B, 2B, 3B... | NEWS5-9: 0, B, B+2B, B+2B+3B... (B = intervalo escolhido);
    # - depois de reabrir, continua na próxima marca FUTURA (o que passou com o app fechado não sai);
    # - "Ativo por" vazio/fora da lista = 72 h; limite conta só envios que saíram de verdade.
    DUR_OPTS = (24, 36, 48, 72)

    def _bln_stop(self, bi, slot, why):
        slot["enabled"] = False
        slot["started_at"] = 0
        self._bln_next_stage[bi] = 0
        self._bln_next_epoch[bi] = 0
        log.info("%s (%s) %s, desativado", self.bln_label(bi), self.bln_ui_label(bi), why)
        if self.on_change:
            self.on_change()

    def _tick_bln(self, bi, slot, now):
        text = (slot.get("text") or "").strip()
        base = int(slot.get("interval") or 0)
        if not slot.get("enabled") or not text or base == 0:
            self._bln_next_stage[bi] = 0
            self._bln_next_epoch[bi] = 0
            return
        if base < 300:
            base = 300  # piso de 5 min, igual o firmware
        dur_h = int(slot.get("active_for") or 0)
        if dur_h not in self.DUR_OPTS:
            dur_h = 72
        dur = dur_h * 3600
        now = int(now)
        started = int(slot.get("started_at") or 0)
        limit = int(slot.get("limit") or 0)

        if started == 0:
            # Começo da campanha: TX1 na hora.
            if not self._send_bln(bi, text):
                return  # porta de TX indisponível: tenta no próximo ciclo, sem começar
            slot["started_at"] = now
            slot["sent"] = 1
            self._bln_next_stage[bi] = 2
            self._bln_next_epoch[bi] = now + base
            if self.on_change:
                self.on_change()
            if limit > 0 and slot["sent"] >= limit:
                self._bln_stop(bi, slot, f"atingiu o limite de envios ({limit})")
            return

        if now < started:
            return  # relógio voltou para trás: não transmite
        elapsed = now - started
        if elapsed >= dur:
            self._bln_stop(bi, slot, f"atingiu o prazo Ativo por ({dur_h}h)")
            return
        if limit > 0 and int(slot.get("sent") or 0) >= limit:
            self._bln_stop(bi, slot, f"atingiu o limite de envios ({limit})")
            return

        if self._bln_next_stage[bi] == 0 or self._bln_next_epoch[bi] == 0:
            # Depois de reabrir o app: reconstrói SÓ a próxima marca futura.
            stage, offset = 2, base
            if bi < 4:
                while offset <= elapsed and offset < dur:
                    stage += 1
                    offset += base
            else:
                while offset <= elapsed and offset < dur:
                    stage += 1
                    offset += base * (stage - 1)
            self._bln_next_stage[bi] = stage
            self._bln_next_epoch[bi] = started + offset

        if now >= self._bln_next_epoch[bi]:
            if not self._send_bln(bi, text):
                return  # tenta de novo no próximo ciclo, a marca continua a mesma
            slot["sent"] = int(slot.get("sent") or 0) + 1
            sent_stage = self._bln_next_stage[bi]
            if bi < 4:
                while True:
                    self._bln_next_epoch[bi] += base
                    self._bln_next_stage[bi] += 1
                    if self._bln_next_epoch[bi] > now:
                        break
            else:
                nxt = sent_stage
                while True:
                    self._bln_next_epoch[bi] += base * nxt
                    nxt += 1
                    if self._bln_next_epoch[bi] > now:
                        break
                self._bln_next_stage[bi] = nxt
            if self.on_change:
                self.on_change()  # grava o total enviado (o limite vale mesmo depois de reabrir)
            if limit > 0 and slot["sent"] >= limit:
                self._bln_stop(bi, slot, f"atingiu o limite de envios ({limit})")

    def _send_bln(self, bi, text) -> bool:
        """Manda o boletim. Devolve False sem avançar nenhum relógio se o envio
        falhar (porta de TX indisponível etc.) - tenta de novo no próximo ciclo."""
        sender = self.make_sender()
        if not sender:
            log.warning("%s: porta de TX não configurada, envio pulado", self.bln_label(bi))
            return False
        addr = self.bln_label(bi)
        try:
            sender.send(addr, text)
        except Exception as e:
            log.warning("%s: falha ao enviar (%s)", addr, e)
            return False
        log.info("%s (%s) enviado: %r", addr, self.bln_ui_label(bi), text)
        return True

    def _tick_object(self, oi, slot, now):
        name = (slot.get("name") or "").strip()
        if not slot.get("enabled") or len(name) < 3:
            self._obj_activated_at[oi] = 0
            self._obj_next_send[oi] = 0
            slot["sent"] = 0
            return

        if self._obj_activated_at[oi] == 0:
            self._obj_activated_at[oi] = now

        permanent = bool(slot.get("permanent"))
        if not permanent:
            hours = slot.get("active_for") or 0
            if hours == 0 or hours > 72:
                hours = 72  # teto rígido - Objects não tem "default", só o teto
            if now - self._obj_activated_at[oi] >= hours * 3600:
                slot["enabled"] = False
                self._obj_activated_at[oi] = 0
                log.info("Object%d atingiu o prazo Active-for, desativado", oi + 1)
                if self.on_change:
                    self.on_change()
                return

        mode = int(slot.get("mode") or 0)
        if mode == 0:
            ivl = slot.get("interval") or 900
            if ivl < 900:
                ivl = 900
        else:
            ivl = 900  # modo Active-for: piso fixo de 15 min pro envio, o teto é o Active-for acima

        if now < self._obj_next_send[oi]:
            return

        sender = self.make_sender()
        if not sender:
            return
        try:
            sender.send_object(
                name,
                float(slot.get("lat") or 0.0),
                float(slot.get("lon") or 0.0),
                slot.get("table") or "/",
                slot.get("symbol") or "r",
                slot.get("text") or "",
            )
        except Exception as e:
            log.warning("Object%d: falha ao enviar (%s)", oi + 1, e)
            return  # tenta de novo no próximo ciclo, não avança o relógio

        self._obj_next_send[oi] = now + ivl
        slot["sent"] = int(slot.get("sent") or 0) + 1
        log.info("Object%d (%s) enviado (#%d)", oi + 1, name, slot["sent"])
        limit = int(slot.get("limit") or 0)
        if not permanent and mode == 0 and limit > 0 and slot["sent"] >= limit:
            slot["enabled"] = False
            self._obj_activated_at[oi] = 0
            log.info("Object%d atingiu o limite de envios (%d), desativado", oi + 1, limit)
            if self.on_change:
                self.on_change()
