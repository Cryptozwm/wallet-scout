from __future__ import annotations

import json
import statistics
import threading
import time
import zlib
from pathlib import Path
from typing import Any
from oss_config import DATA_DIR

DB_PATH = DATA_DIR / "holder-snaps.sqlite3"
VERSION = "1"
PANEL_GAP = 3600
SIGNAL_MAX_AGE = 900
SETTLE = 86400
PANEL_REVIEW_MAX = 60
GIVE_UP_AFTER = 3 * 86400
FLAG_ORDER = "Plfasoubhktn"

SCHEMA = """
CREATE TABLE IF NOT EXISTS snaps (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  at INTEGER NOT NULL, source TEXT NOT NULL, chain TEXT NOT NULL, ca TEXT NOT NULL, symbol TEXT DEFAULT '',
  signal_id INTEGER, signal_at INTEGER, strength TEXT DEFAULT '', signal_mcap REAL,
  mcap REAL, feats TEXT NOT NULL, holders BLOB, ver TEXT DEFAULT '',
  settled INTEGER DEFAULT 0, checked_at INTEGER, tries INTEGER DEFAULT 0, judged_with TEXT DEFAULT '', note TEXT DEFAULT '',
  base REAL, peak REAL, peak_at INTEGER, trough REAL, dip REAL, result TEXT DEFAULT '',
  max1h REAL, max6h REAL, max24h REAL, ch1h REAL, ch6h REAL, ch24h REAL, sims TEXT, candles BLOB
);
CREATE INDEX IF NOT EXISTS idx_snaps_token ON snaps(chain, ca, at);
CREATE INDEX IF NOT EXISTS idx_snaps_open ON snaps(settled, source, at);
CREATE UNIQUE INDEX IF NOT EXISTS idx_snaps_signal ON snaps(signal_id) WHERE signal_id IS NOT NULL;
"""

_lock = threading.Lock()
_ready = False


def connect():
    import sqlite3
    global _ready
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    if not _ready:
        conn.executescript(SCHEMA)
        _ready = True
    return conn


def _run(fn):
    with _lock:
        conn = connect()
        try:
            out = fn(conn)
            conn.commit()
            return out
        finally:
            conn.close()


def _num(v: Any) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def mcap_from(holders: list[dict[str, Any]]) -> float | None:
    vals = [_num(h.get("usd")) / (_num(h.get("pct")) / 100) for h in holders
            if not h.get("pool") and _num(h.get("pct")) >= 0.01 and _num(h.get("usd")) > 0]
    return round(statistics.median(vals), 2) if vals else None


def _plats(w: dict[str, Any]) -> set[str]:
    return {str(p.get("platform") or "").lower() for p in (w.get("platforms") or [])}


def _flags(h: dict[str, Any], w: dict[str, Any] | None) -> str:
    on = set()
    if h.get("pool"):
        on.add("P")
    if h.get("twitter"):
        on.add("n")
    if w:
        on.add("l")
        plats = _plats(w)
        for flag, ok in (("f", w.get("follow")), ("a", w.get("avoid")), ("s", (w.get("sm") or {}).get("watch")),
                         ("o", "fomo" in plats), ("u", any("pump" in p for p in plats)), ("b", w.get("bot")),
                         ("h", w.get("hft")), ("k", w.get("private")), ("t", w.get("trade"))):
            if ok:
                on.add(flag)
    return "".join(c for c in FLAG_ORDER if c in on)


def features(holders: list[dict[str, Any]], info: dict[str, dict[str, Any]],
             flow: dict[str, Any] | None = None) -> tuple[dict[str, Any], list[list[Any]]]:
    people = [h for h in holders if not h.get("pool")]
    pools = [h for h in holders if h.get("pool")]
    hits = [h for h in people if h["address"] in info]

    def pct(rows: list[dict[str, Any]]) -> float:
        return round(sum(_num(h.get("pct")) for h in rows), 4)

    def pick(test) -> list[dict[str, Any]]:
        return [h for h in hits if test(info[h["address"]])]

    groups = {
        "lib": hits,
        "follow": pick(lambda w: w.get("follow")),
        "avoid": pick(lambda w: w.get("avoid")),
        "smart": pick(lambda w: (w.get("sm") or {}).get("watch")),
        "platform": pick(lambda w: w.get("platforms")),
        "fomo": pick(lambda w: "fomo" in _plats(w)),
        "pump": pick(lambda w: any("pump" in p for p in _plats(w))),
        "bot": pick(lambda w: w.get("bot")),
        "hft": pick(lambda w: w.get("hft")),
        "private": pick(lambda w: w.get("private")),
        "traded": pick(lambda w: w.get("trade")),
        "kol": [h for h in people if h.get("twitter")],
    }
    feats: dict[str, Any] = {"n": len(holders), "people": len(people), "pools": len(pools), "poolPct": pct(pools),
                             "top1Pct": round(_num(people[0].get("pct")), 4) if people else 0.0,
                             "top10Pct": pct(people[:10]), "top100Pct": pct(people)}
    for name, rows in groups.items():
        feats[name] = len(rows)
        feats[name + "Pct"] = pct(rows)
    grades: dict[str, int] = {}
    for h in hits:
        g = info[h["address"]].get("grade") or ""
        if g:
            grades[g] = grades.get(g, 0) + 1
    feats["grades"] = grades
    feats["mcap"] = mcap_from(holders)
    if flow is not None:
        feats["smFlow"] = {k: flow.get(k) for k in ("wallets", "buy", "sell", "last")}
    rows = []
    for h in holders:
        w = info.get(h["address"])
        labels = [x["id"] for x in (w.get("labels") or [])][:12] if w else []
        rows.append([h.get("rank"), h["address"], round(_num(h.get("pct")), 4), round(_num(h.get("usd")), 2),
                     _flags(h, w), (w.get("grade") or "") if w else "", labels])
    return feats, rows


def pack(obj: Any) -> bytes:
    return zlib.compress(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), 9)


def unpack(blob: bytes | None) -> Any:
    return json.loads(zlib.decompress(blob)) if blob else None


def panel_due(chain: str, ca: str, now: int | None = None) -> bool:
    now = int(now or time.time())
    row = _run(lambda conn: conn.execute("SELECT MAX(at) FROM snaps WHERE chain=? AND ca=? AND source='panel'", (chain, ca)).fetchone())
    return not (row and row[0] and now - row[0] < PANEL_GAP)


def save(source: str, chain: str, ca: str, symbol: str, holders: list[dict[str, Any]], info: dict[str, dict[str, Any]],
         at: int, flow: dict[str, Any] | None = None, signal: dict[str, Any] | None = None) -> int | None:
    if not holders:
        return None
    feats, rows = features(holders, info, flow)
    sig = signal or {}

    def work(conn) -> int | None:
        if source == "panel":
            last = conn.execute("SELECT MAX(at) FROM snaps WHERE chain=? AND ca=? AND source='panel'", (chain, ca)).fetchone()[0]
            if last and at - last < PANEL_GAP:
                return None
        cur = conn.execute(
            "INSERT OR IGNORE INTO snaps (at, source, chain, ca, symbol, signal_id, signal_at, strength, signal_mcap, mcap, feats, holders, ver) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (int(at), source, chain, ca, (symbol or "")[:40], sig.get("id"), sig.get("at"), sig.get("strength") or "",
             sig.get("mcap"), feats.get("mcap"), json.dumps(feats, ensure_ascii=False), pack(rows), VERSION))
        return cur.lastrowid if cur.rowcount else None
    return _run(work)


def signal_ids(ids: list[int]) -> set[int]:
    if not ids:
        return set()
    return _run(lambda conn: {r[0] for r in conn.execute(
        f"SELECT signal_id FROM snaps WHERE signal_id IN ({','.join('?' * len(ids))})", ids)})


def pending_signal(limit: int = 2000) -> list[dict[str, Any]]:
    return [dict(r) for r in _run(lambda conn: conn.execute(
        "SELECT id, at, chain, ca, signal_id FROM snaps WHERE settled=0 AND source='signal' ORDER BY at LIMIT ?", (limit,)).fetchall())]


def pending_panel(before: int, limit: int = PANEL_REVIEW_MAX) -> list[dict[str, Any]]:
    return [dict(r) for r in _run(lambda conn: conn.execute(
        "SELECT id, at, chain, ca, symbol, tries FROM snaps WHERE settled=0 AND source='panel' AND at<=? ORDER BY at LIMIT ?",
        (before, limit)).fetchall())]


def outcome(candles: list[tuple], t0: int) -> dict[str, Any]:
    import smart_money as sm
    cs = sorted(c for c in candles if t0 <= c[0] < t0 + SETTLE and c[3] > 0 and c[4] > 0)
    j = sm.judge_signal(None, t0, cs, t0 + SETTLE, None)
    out = {k: j.get(k) for k in ("base", "peak", "peak_at", "trough", "dip", "result", "ch1h", "ch24h", "sims", "note")}
    out.update(max1h=None, max6h=None, max24h=None, ch6h=None)
    base = j.get("base")
    if base:
        for hours in (1, 6, 24):
            highs = [c[3] for c in cs if c[0] < t0 + hours * 3600]
            out[f"max{hours}h"] = round(max(highs) / base, 4) if highs else None
        closes = [c[5] for c in cs if c[0] + c[1] <= t0 + 6 * 3600 and c[5] > 0]
        out["ch6h"] = closes[-1] / base - 1 if closes and cs[-1][0] + cs[-1][1] >= t0 + 6 * 3600 else None
    return out


def save_outcome(snap_id: int, res: dict[str, Any], judged_with: str, candles: list[tuple] | None = None) -> None:
    def work(conn) -> None:
        conn.execute(
            "UPDATE snaps SET settled=1, checked_at=?, judged_with=?, note=?, base=?, peak=?, peak_at=?, trough=?, dip=?, result=?, "
            "max1h=?, max6h=?, max24h=?, ch1h=?, ch6h=?, ch24h=?, sims=?, candles=? WHERE id=?",
            (int(time.time()), judged_with, (res.get("note") or "")[:200], res.get("base"), res.get("peak"), res.get("peak_at"),
             res.get("trough"), res.get("dip"), res.get("result") or "", res.get("max1h"), res.get("max6h"), res.get("max24h"),
             res.get("ch1h"), res.get("ch6h"), res.get("ch24h"), None if res.get("sims") is None else json.dumps(res["sims"]),
             _pack_candles(candles) if candles else None, snap_id))
    _run(work)


def _pack_candles(candles: list[tuple]) -> bytes:
    import smart_money as sm
    return sm.pack_candles(candles)


def failed(snap_id: int, error: str, give_up: bool) -> None:
    _run(lambda conn: conn.execute(
        "UPDATE snaps SET tries=tries+1, checked_at=?, note=?, settled=? WHERE id=?",
        (int(time.time()), ("放弃：" if give_up else "") + error[:180], 1 if give_up else 0, snap_id)))


def stats() -> dict[str, Any]:
    if not DB_PATH.exists():
        return {"version": VERSION, "total": 0}

    def work(conn) -> dict[str, Any]:
        out: dict[str, Any] = {"version": VERSION}
        for r in conn.execute("SELECT source, COUNT(*) n, SUM(settled) s, MAX(at) last, "
                              "SUM(CASE WHEN at>=? THEN 1 ELSE 0 END) day FROM snaps GROUP BY source", (int(time.time()) - 86400,)):
            out[r["source"]] = {"total": r["n"], "settled": r["s"] or 0, "last": r["last"], "day": r["day"]}
        out["total"] = sum(v["total"] for v in out.values() if isinstance(v, dict))
        return out
    return _run(work)
