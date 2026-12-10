"""Camada de banco de dados (SQLite) do APRS Plus."""
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone

_local = threading.local()
_db_path = "aprs_dashboard.db"
_write_lock = threading.Lock()


def configure(path: str):
    global _db_path
    _db_path = path


def _get_conn():
    if not hasattr(_local, "conn"):
        conn = sqlite3.connect(_db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        _local.conn = conn
    return _local.conn


@contextmanager
def cursor():
    conn = _get_conn()
    cur = conn.cursor()
    try:
        yield cur
        conn.commit()
    finally:
        cur.close()


def init_db():
    with cursor() as cur:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS sightings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                direction TEXT NOT NULL CHECK(direction IN ('inbound','outbound')),
                station TEXT NOT NULL,
                distance_km REAL,
                lat REAL,
                lon REAL,
                path TEXT,
                via TEXT,
                raw TEXT
            )
            """
        )
        cur.execute("CREATE INDEX IF NOT EXISTS idx_sightings_station ON sightings(station)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_sightings_direction ON sightings(direction)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_sightings_ts ON sightings(ts)")
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS positions (
                station TEXT PRIMARY KEY,
                lat REAL NOT NULL,
                lon REAL NOT NULL,
                last_seen TEXT NOT NULL
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts_sent TEXT NOT NULL,
                to_station TEXT NOT NULL,
                from_station TEXT NOT NULL,
                text TEXT NOT NULL,
                msgid TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'enviada',
                ts_acked TEXT
            )
            """
        )
        # 2.0.1: tráfego da REGIÃO (APRS-IS, raio grande), guardado à parte e só
        # em resumo, para o Mapa mostrar o alcance de qualquer estação. Não entra
        # em sightings, então não aparece nas listas, no Resumo nem nos Rankings.
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS region_pos (
                station TEXT PRIMARY KEY,
                lat REAL NOT NULL,
                lon REAL NOT NULL,
                phg TEXT,
                path TEXT,
                ts TEXT NOT NULL
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS region_link (
                day TEXT NOT NULL,
                heard_by TEXT NOT NULL,
                station TEXT NOT NULL,
                n INTEGER NOT NULL,
                last TEXT NOT NULL,
                PRIMARY KEY (day, heard_by, station)
            )
            """
        )
        cur.execute("CREATE INDEX IF NOT EXISTS idx_region_link_station ON region_link(station)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_region_link_heard ON region_link(heard_by)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_region_pos_ts ON region_pos(ts)")
        # Migração leve: bancos criados antes da coluna 'via' existir.
        cur.execute("PRAGMA table_info(sightings)")
        cols = {row["name"] for row in cur.fetchall()}
        if "via" not in cols:
            cur.execute("ALTER TABLE sightings ADD COLUMN via TEXT")


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def update_position(station: str, lat: float, lon: float, ts: str = None):
    ts = ts or now_iso()
    with cursor() as cur:
        cur.execute(
            """
            INSERT INTO positions (station, lat, lon, last_seen)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(station) DO UPDATE SET lat=excluded.lat, lon=excluded.lon, last_seen=excluded.last_seen
            """,
            (station, lat, lon, ts),
        )


def get_position(station: str):
    with cursor() as cur:
        cur.execute("SELECT lat, lon FROM positions WHERE station = ?", (station,))
        row = cur.fetchone()
        return (row["lat"], row["lon"]) if row else None


def insert_sighting(direction, station, distance_km=None, lat=None, lon=None, path=None, via=None, raw=None, ts=None):
    ts = ts or now_iso()
    with cursor() as cur:
        cur.execute(
            """
            INSERT INTO sightings (ts, direction, station, distance_km, lat, lon, path, via, raw)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (ts, direction, station, distance_km, lat, lon, path, via, raw),
        )


def insert_message(to_station, from_station, text, msgid, ts=None):
    ts = ts or now_iso()
    with cursor() as cur:
        cur.execute(
            """
            INSERT INTO messages (ts_sent, to_station, from_station, text, msgid, status)
            VALUES (?, ?, ?, ?, ?, 'enviada')
            """,
            (ts, to_station, from_station, text, msgid),
        )
        return cur.lastrowid


def insert_received_message(from_station, to_station, text, msgid, ts=None):
    """
    Mensagem de texto (não-ack) recebida por RF endereçada a nós. Sem isso,
    o dashboard só registrava mensagens que NÓS enviamos (e seus acks) —
    uma mensagem chegando de outra estação nunca aparecia na lista.
    Dedup simples por (from_station, msgid) pra não duplicar em cada retry
    do remetente.
    """
    ts = ts or now_iso()
    with cursor() as cur:
        if msgid:
            cur.execute(
                "SELECT id FROM messages WHERE from_station = ? AND msgid = ? AND status = 'recebida'",
                (from_station, msgid),
            )
            if cur.fetchone():
                return None
        cur.execute(
            """
            INSERT INTO messages (ts_sent, to_station, from_station, text, msgid, status)
            VALUES (?, ?, ?, ?, ?, 'recebida')
            """,
            (ts, to_station, from_station, text, msgid or ""),
        )
        return cur.lastrowid


def mark_message_acked(acker_station, msgid, ts=None):
    """
    Chamado quando um pacote 'ackNNN' chega de volta. 'acker_station' é quem
    mandou o ack (ou seja, o destinatário original da nossa mensagem) — marca
    a mensagem que NÓS enviamos pra essa estação com esse msgid.
    """
    ts = ts or now_iso()
    with cursor() as cur:
        cur.execute(
            """
            UPDATE messages SET status = 'confirmada (ack)', ts_acked = ?
            WHERE to_station = ? AND msgid = ? AND status = 'enviada'
            """,
            (ts, acker_station, msgid),
        )
        return cur.rowcount


def list_messages(limit=100):
    with cursor() as cur:
        cur.execute("SELECT * FROM messages ORDER BY ts_sent DESC LIMIT ?", (limit,))
        return [dict(r) for r in cur.fetchall()]


def summary():
    with cursor() as cur:
        cur.execute("SELECT COUNT(*) c FROM sightings")
        total = cur.fetchone()["c"]
        cur.execute("SELECT direction, COUNT(*) c, COUNT(DISTINCT station) s FROM sightings GROUP BY direction")
        by_dir = {r["direction"]: {"packets": r["c"], "stations": r["s"]} for r in cur.fetchall()}
        cur.execute("SELECT MAX(ts) t FROM sightings")
        last = cur.fetchone()["t"]
    return {"total_packets": total, "by_direction": by_dir, "last_seen": last}


def timeseries(direction=None, days=30):
    q = """
        SELECT substr(ts,1,10) day, COUNT(*) c
        FROM sightings
        WHERE ts >= datetime('now', ?)
    """
    params = [f"-{days} days"]
    if direction:
        q += " AND direction = ?"
        params.append(direction)
    q += " GROUP BY day ORDER BY day"
    with cursor() as cur:
        cur.execute(q, params)
        return [{"day": r["day"], "count": r["c"]} for r in cur.fetchall()]


def most_heard(direction=None, limit=20):
    q = "SELECT station, COUNT(*) c, MAX(ts) last FROM sightings WHERE 1=1"
    params = []
    if direction:
        q += " AND direction = ?"
        params.append(direction)
        # No sentido "outbound", tráfego regional (não é sobre o seu digi)
        # não deve poluir esse ranking — só quem de fato ouviu seu digi.
        if direction == "outbound":
            q += " AND (via IS NULL OR via != 'rede (regional)')"
    q += " GROUP BY station ORDER BY c DESC LIMIT ?"
    params.append(limit)
    with cursor() as cur:
        cur.execute(q, params)
        return [{"station": r["station"], "packets": r["c"], "last_seen": r["last"]} for r in cur.fetchall()]


def dx_ranking(direction=None, limit=20):
    q = """
        SELECT station, MAX(distance_km) best_km, MIN(ts) first_seen, MAX(ts) last_seen, COUNT(*) c
        FROM sightings
        WHERE distance_km IS NOT NULL
    """
    params = []
    if direction:
        q += " AND direction = ?"
        params.append(direction)
        if direction == "outbound":
            q += " AND (via IS NULL OR via != 'rede (regional)')"
    q += " GROUP BY station ORDER BY best_km DESC LIMIT ?"
    params.append(limit)
    with cursor() as cur:
        cur.execute(q, params)
        return [
            {
                "station": r["station"],
                "best_km": round(r["best_km"], 2),
                "first_seen": r["first_seen"],
                "last_seen": r["last_seen"],
                "packets": r["c"],
            }
            for r in cur.fetchall()
        ]


def search(q=None, direction=None, via=None, date_from=None, date_to=None, limit=200):
    sql = "SELECT * FROM sightings WHERE 1=1"
    params = []
    if q:
        sql += " AND station LIKE ?"
        params.append(f"%{q.upper()}%")
    if direction:
        sql += " AND direction = ?"
        params.append(direction)
    if via:
        sql += " AND via = ?"
        params.append(via)
    if date_from:
        sql += " AND ts >= ?"
        params.append(date_from)
    if date_to:
        sql += " AND ts <= ?"
        params.append(date_to + "T23:59:59")
    sql += " ORDER BY ts DESC LIMIT ?"
    params.append(limit)
    with cursor() as cur:
        cur.execute(sql, params)
        return [dict(r) for r in cur.fetchall()]


def recent(direction=None, page=1, page_size=50):
    """Pacotes mais recentes, paginado — estilo 'LAST HEARD' do firmware do digi."""
    offset = (page - 1) * page_size
    sql = "SELECT * FROM sightings WHERE 1=1"
    params = []
    if direction:
        sql += " AND direction = ?"
        params.append(direction)
    sql += " ORDER BY ts DESC LIMIT ? OFFSET ?"
    params += [page_size, offset]
    with cursor() as cur:
        cur.execute(sql, params)
        return [dict(r) for r in cur.fetchall()]


def recent_count(direction=None):
    sql = "SELECT COUNT(*) c FROM sightings WHERE 1=1"
    params = []
    if direction:
        sql += " AND direction = ?"
        params.append(direction)
    with cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchone()["c"]


def history_by_date(date: str):
    with cursor() as cur:
        cur.execute(
            "SELECT * FROM sightings WHERE substr(ts,1,10) = ? ORDER BY ts",
            (date,),
        )
        return [dict(r) for r in cur.fetchall()]


def available_dates():
    with cursor() as cur:
        cur.execute("SELECT DISTINCT substr(ts,1,10) day FROM sightings ORDER BY day DESC")
        return [r["day"] for r in cur.fetchall()]


# ---------------------------------------------------------------------------
# 2.0.0: aba Mapa (alcance RX/TX real + PHG)
# ---------------------------------------------------------------------------
_ALIASES = ("WIDE", "TRACE", "RELAY")


def first_heard_by(path: str):
    """Quem ouviu o NOSSO pacote direto pelo RF, a partir do caminho de um
    pacote do próprio digi visto no APRS-IS (via 'rede (confirma alcance)').

    - Nenhum salto usado antes do qA*  -> o próprio iGate ouviu direto.
    - Algum salto usado (*)            -> o PRIMEIRO indicativo de verdade no
      caminho (não WIDE/TRACE/RELAY) foi o digi que ouviu direto; o iGate
      só recebeu depois, por ele.
    - Só alias usado, sem indicativo   -> não dá pra saber quem foi: None.
    É a mesma regra do aprs.fi. Retorna o indicativo ou None."""
    hops, gate = [], None
    parts = [p for p in (path or "").split(",") if p]
    if any(p.rstrip("*").upper() in ("TCPIP", "TCPXX", "NOGATE", "RFONLY") for p in parts):
        return None  # veio pela internet, não pelo RF
    for i, h in enumerate(parts):
        if h.upper().startswith("Q"):
            gate = parts[i + 1].rstrip("*") if i + 1 < len(parts) else None
            break
        hops.append(h)
    used = [i for i, h in enumerate(hops) if h.endswith("*")]
    if not used:
        return gate
    for h in hops[: used[-1] + 1]:
        base = h.rstrip("*")
        if not base.upper().startswith(_ALIASES):
            return base
    return None


def _phg_of(raw: str):
    import re
    m = re.search(r"PHG(\d{4})", raw or "")
    return m.group(1) if m else None


def map_data(digi_call: str, hours: int = 0):
    """Estações com posição conhecida e o que aconteceu com cada uma no
    período (hours=0 -> tudo): d = ouvi direto, r = ouvi por digi,
    t = me ouviu direto (ver first_heard_by), n = só vista na rede."""
    since = None
    if hours:
        from datetime import timedelta
        since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")
    where = " AND ts >= ?" if since else ""
    args = (since,) if since else ()
    kind = {"direto": "d", "repetido": "r", "rede (regional)": "n"}
    st = {}

    def S(call):
        return st.setdefault(call, {"c": call, "d": 0, "r": 0, "t": 0, "n": 0, "last": None, "phg": None})

    with cursor() as cur:
        cur.execute(
            "SELECT station, via, COUNT(*) c, MAX(ts) last FROM sightings "
            "WHERE via IN ('direto','repetido','rede (regional)')" + where + " GROUP BY station, via",
            args,
        )
        for r in cur.fetchall():
            s = S(r["station"])
            s[kind[r["via"]]] += r["c"]
            if not s["last"] or r["last"] > s["last"]:
                s["last"] = r["last"]
        cur.execute(
            "SELECT path, ts FROM sightings WHERE via = 'rede (confirma alcance)'" + where, args
        )
        for r in cur.fetchall():
            who = first_heard_by(r["path"])
            if not who or who.upper() == digi_call.upper():
                continue
            s = S(who.upper())
            s["t"] += 1
            if not s["last"] or r["ts"] > s["last"]:
                s["last"] = r["ts"]

        cur.execute("SELECT station, lat, lon FROM positions")
        pos = {r["station"]: (r["lat"], r["lon"]) for r in cur.fetchall()}

        # PHG: último pacote de cada estação (e do próprio digi) que trouxe PHG.
        cur.execute(
            "SELECT raw FROM sightings WHERE id IN ("
            " SELECT MAX(id) FROM sightings WHERE raw LIKE '%PHG%' GROUP BY substr(raw, 1, instr(raw, '>') - 1))"
        )
        phg = {}
        for r in cur.fetchall():
            raw = r["raw"] or ""
            src = raw.split(">", 1)[0].upper()
            p = _phg_of(raw)
            if src and p:
                phg[src] = p

    out = []
    for call, s in st.items():
        if call.upper() == digi_call.upper() or call not in pos:
            continue
        s["la"], s["lo"] = pos[call]
        s["phg"] = phg.get(call.upper())
        out.append(s)
    # 2.0.1: estações da região ativas no período (cinza, clicáveis), para o mapa
    # não ficar vazio quando a sua placa ouviu pouco.
    with cursor() as cur:
        reg = known_in_period(cur, since)
    shown = {s["c"] for s in out} | {digi_call.upper()}
    others = [{"c": c, "la": la, "lo": lo} for c, (la, lo) in reg.items() if c not in shown]
    return {"stations": out, "home_phg": phg.get(digi_call.upper()), "others": others,
            "no_position_tx": sorted(c for c, s in st.items() if s["t"] and c not in pos)}


def _split_raw(raw: str):
    """'SRC>DEST,PATH...:payload' -> (SRC, 'PATH,...') em maiúsculas, ou (None, None)."""
    if not raw or ">" not in raw or ":" not in raw:
        return None, None
    head = raw.split(":", 1)[0]
    src, rest = head.split(">", 1)
    return src.strip().upper(), ",".join(p.strip().upper() for p in rest.split(",")[1:])


def map_data_other(station: str, hours: int = 0):
    """2.0.0: alcance de OUTRA estação (não a do app), tirado só do caminho dos
    pacotes já guardados (RF da sua placa + rede no raio do filtro):
      d = esta estação ouviu a outra direto (foi a primeira a repetir/gatear)
      t = a outra ouviu esta estação direto (primeira a repetir/gatear o pacote dela)
    O APRS-IS só repassa a primeira cópia de cada pacote, então o alcance sai
    igual ou MENOR que o real, nunca maior."""
    X = station.upper()
    since = None
    if hours:
        from datetime import timedelta
        since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")
    st, phg = {}, {}

    def S(call):
        return st.setdefault(call, {"c": call, "d": 0, "r": 0, "t": 0, "n": 0, "last": None, "phg": None})

    with cursor() as cur:
        q = "SELECT ts, raw FROM sightings WHERE raw LIKE ?"
        args = ["%" + X + "%"]  # só pacotes que citam a estação (origem ou caminho)
        if since:
            q += " AND ts >= ?"
            args.append(since)
        cur.execute(q, args)
        rows = cur.fetchall()
        cur.execute("SELECT station, lat, lon FROM positions")
        pos = {r["station"]: (r["lat"], r["lon"]) for r in cur.fetchall()}
        cur.execute(
            "SELECT raw FROM sightings WHERE id IN ("
            " SELECT MAX(id) FROM sightings WHERE raw LIKE '%PHG%' GROUP BY substr(raw, 1, instr(raw, '>') - 1))"
        )
        for r in cur.fetchall():
            src, _ = _split_raw(r["raw"])
            p = _phg_of(r["raw"])
            if src and p:
                phg[src] = p
        # 2.0.1: resumo da região (APRS-IS, raio grande): quem X ouviu direto e quem ouviu X.
        reg = region_positions(cur)
        q = "SELECT heard_by, station, SUM(n) n, MAX(last) last FROM region_link WHERE (heard_by = ? OR station = ?)"
        a = [X, X]
        if since:
            q += " AND last >= ?"
            a.append(since)
        cur.execute(q + " GROUP BY heard_by, station", a)
        links = cur.fetchall()
    for c, (la, lo, p) in reg.items():
        pos.setdefault(c, (la, lo))
        if p and c not in phg:
            phg[c] = p

    seen = set()
    for r in rows:
        src, path = _split_raw(r["raw"])
        if not src:
            continue
        who = first_heard_by(path)
        if not who:
            continue
        who = who.upper()
        key = (r["raw"], who)
        if key in seen:  # o mesmo pacote gravado duas vezes (RF + rede) conta uma vez só
            continue
        seen.add(key)
        if who == X and src != X:
            s = S(src); s["d"] += 1
        elif src == X and who != X:
            s = S(who); s["t"] += 1
        else:
            continue
        if not s["last"] or r["ts"] > s["last"]:
            s["last"] = r["ts"]

    # Região: o mesmo pacote pode estar nos dois lados (sua rede + região), então
    # vale o MAIOR dos dois números, nunca a soma.
    reg_d, reg_t = {}, {}
    for r in links:
        if r["heard_by"] == X and r["station"] != X:
            reg_d[r["station"]] = r
        elif r["station"] == X and r["heard_by"] != X:
            reg_t[r["heard_by"]] = r
    for key, tbl in (("d", reg_d), ("t", reg_t)):
        for c, r in tbl.items():
            s = S(c)
            s[key] = max(s[key], r["n"])
            if not s["last"] or r["last"] > s["last"]:
                s["last"] = r["last"]

    out = []
    for call, s in st.items():
        if call not in pos:
            continue
        s["la"], s["lo"] = pos[call]
        s["phg"] = phg.get(call)
        out.append(s)
    home = None
    if X in pos:
        home = {"c": X, "la": pos[X][0], "lo": pos[X][1], "phg": phg.get(X)}
    # Outras estações conhecidas (só posição): aparecem quando esta estação não
    # tem dados de alcance (mapa não fica vazio) ou com "Estações só da rede".
    # Também servem para a opção "Estações só da rede" nesta tela.
    shown = {s["c"] for s in out}
    # 2.0.1: com a região ligada, só as estações ativas no período (o mapa não enche
    # com tudo que já passou); sem dados da região, todas as conhecidas, como antes.
    with cursor() as cur:
        src = known_in_period(cur, since)
    others = [{"c": c, "la": la, "lo": lo} for c, (la, lo) in src.items() if c != X and c not in shown]
    return {"stations": out, "home": home, "others": others,
            "no_position_tx": sorted(c for c, s in st.items() if s["t"] and c not in pos)}


# ---------------------------------------------------------------------------
# 2.0.1: tráfego da região (só para o Mapa)
# ---------------------------------------------------------------------------
REGION_KEEP_DAYS = 90


def region_flush(positions: dict, links: dict):
    """Grava de uma vez o que o feed da região juntou nos últimos segundos.
    positions: {station: (lat, lon, phg, path, ts)}
    links:     {(day, heard_by, station): (n, last)}"""
    if not positions and not links:
        return
    with cursor() as cur:
        for st, (la, lo, phg, path, ts) in positions.items():
            cur.execute(
                "INSERT INTO region_pos(station, lat, lon, phg, path, ts) VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(station) DO UPDATE SET lat=excluded.lat, lon=excluded.lon, "
                "phg=COALESCE(excluded.phg, region_pos.phg), path=excluded.path, ts=excluded.ts",
                (st, la, lo, phg, path, ts),
            )
        for (day, hb, st), (n, last) in links.items():
            cur.execute(
                "INSERT INTO region_link(day, heard_by, station, n, last) VALUES (?,?,?,?,?) "
                "ON CONFLICT(day, heard_by, station) DO UPDATE SET n=region_link.n+excluded.n, last=excluded.last",
                (day, hb, st, n, last),
            )


def region_prune(days: int = REGION_KEEP_DAYS):
    """Apaga o resumo da região mais velho que `days` dias (o banco não cresce sem fim)."""
    from datetime import timedelta
    cut = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    with cursor() as cur:
        cur.execute("DELETE FROM region_link WHERE day < ?", (cut[:10],))
        cur.execute("DELETE FROM region_pos WHERE ts < ?", (cut,))


def _region_since(hours):
    if not hours:
        return None
    from datetime import timedelta
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")


def region_positions(cur, since=None):
    q = "SELECT station, lat, lon, phg FROM region_pos"
    args = ()
    if since:
        q += " WHERE ts >= ?"
        args = (since,)
    cur.execute(q, args)
    return {r["station"]: (r["lat"], r["lon"], r["phg"]) for r in cur.fetchall()}


def known_in_period(cur, since=None):
    """2.0.1: estações com posição vistas no período: as da sua rede/placa
    (positions.last_seen) + as da região. Sem período = todas."""
    q, a = "SELECT station, lat, lon FROM positions", ()
    if since:
        q += " WHERE last_seen >= ?"
        a = (since,)
    cur.execute(q, a)
    out = {r["station"]: (r["lat"], r["lon"]) for r in cur.fetchall()}
    for c, (la, lo, _p) in region_positions(cur, since).items():
        out.setdefault(c, (la, lo))
    return out


def known_stations():
    """Indicativos com posição conhecida (para o campo de busca do Mapa)."""
    with cursor() as cur:
        cur.execute("SELECT station FROM positions UNION SELECT station FROM region_pos ORDER BY station")
        return [r["station"] for r in cur.fetchall()]


def station_path(station: str, digi_call: str):
    """2.0.0: caminho do último pacote DA estação, salto por salto, como o
    aprs.fi/aprs.to mostram ao passar o mouse: origem -> digis que repetiram
    (os que usaram o salto) -> quem recebeu (iGate do qA*, ou a sua placa
    quando veio pelo RF local). Devolve a lista com posição (quando conhecida)."""
    X = station.upper()
    with cursor() as cur:
        cur.execute(
            "SELECT ts, raw FROM sightings WHERE raw LIKE ? ORDER BY id DESC LIMIT 1", (X + ">%",)
        )
        row = cur.fetchone()
        if not row:
            # 2.0.1: estação só da região: usa o último caminho guardado no resumo.
            cur.execute("SELECT ts, station, path FROM region_pos WHERE station = ?", (X,))
            rp = cur.fetchone()
            if not rp or not rp["path"]:
                return None
            row = {"ts": rp["ts"], "raw": f"{X}>APRS,{rp['path']}:"}
        cur.execute("SELECT station, lat, lon FROM positions")
        pos = {r["station"]: (r["lat"], r["lon"]) for r in cur.fetchall()}
        for c, (la, lo, _p) in region_positions(cur).items():
            pos.setdefault(c, (la, lo))
    src, path = _split_raw(row["raw"])
    parts = [p for p in (path or "").split(",") if p]
    hops, receiver, internet = [], None, False
    for i, h in enumerate(parts):
        b = h.rstrip("*")
        if b in ("TCPIP", "TCPXX", "NOGATE", "RFONLY"):
            internet = True
        if b.startswith("Q"):
            receiver = parts[i + 1].rstrip("*") if i + 1 < len(parts) else None
            break
        hops.append(h)
    used = [i for i, h in enumerate(hops) if h.endswith("*")]
    digis = []
    if used:
        for h in hops[: used[-1] + 1]:
            b = h.rstrip("*")
            if not b.startswith(_ALIASES):
                digis.append(b)
    if receiver is None and not internet:
        receiver = digi_call.upper()  # veio pelo RF da sua placa (KISS local)
    chain = [src] + digis + ([receiver] if receiver and receiver != (digis[-1] if digis else src) else [])
    out = []
    for c in chain:
        p = pos.get(c)
        out.append({"c": c, "la": p[0] if p else None, "lo": p[1] if p else None})
    return {"ts": row["ts"], "path": path, "hops": out, "internet": internet}
