from __future__ import annotations

import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from typing import Any, Callable

import wallet_library as wl

PATHS = {"/api/pump/run", "/api/pump/run-status", "/api/pump/run-stop"}
API = "https://frontend-api-v3.pump.fun"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/139.0.0.0 Safari/537.36"
B58 = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
PAGE_SIZE, MAX_PAGES = 200, 100
BAD_LOSS, BAD_SLACK = 1.02, 5
GAP = 0.6
RETRY_EMPTY = (2, 5, 12)
BACKOFF_TRIES = 4
FLUSH_EVERY = 5
AUTO_HOUR = 5
AUTO_HOURS = 12
AUTO_KEY = "pump_auto:last"


class Blocked(RuntimeError):
    pass


class HttpError(RuntimeError):
    def __init__(self, message: str, status: int) -> None:
        super().__init__(message)
        self.status = status


_lock = threading.Lock()
_stop = threading.Event()
_pace = threading.Lock()
_last_call = 0.0
_job: dict[str, Any] = {"running": False}


def _get(url: str) -> Any:
    global _last_call
    for k in range(BACKOFF_TRIES + 1):
        if _stop.is_set():
            raise RuntimeError("已停止")
        with _pace:
            wait = GAP - (time.time() - _last_call)
            if wait > 0:
                time.sleep(wait)
            _last_call = time.time()
        status, body = 0, b""
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=30) as resp:
                status, body = resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            status, body = exc.code, exc.read()[:2000]
        except (urllib.error.URLError, TimeoutError, OSError):
            status = 0
        if 200 <= status < 300:
            try:
                return json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise Blocked("pump.fun 回的不是数据（可能要过人机验证），先停下来，改用「盈利」书签") from exc
        if status == 403:
            text = body.decode("utf-8", "replace")
            if "client not allowed" in text.lower():
                path = urllib.parse.urlsplit(url).path[:60]
                raise Blocked(f"pump.fun 不让网站以外的程序读这个接口（Client not allowed：{path}），要等 Wallet Scout 更新")
            raise Blocked("pump.fun 挡下服务器直接读（HTTP 403），先停下来，改用「盈利」书签")
        if status and status != 429 and status < 500:
            raise HttpError(f"pump.fun 回 HTTP {status}", status)
        if k >= BACKOFF_TRIES:
            raise RuntimeError(f"pump.fun 一直回 HTTP {status}" if status else "连不上 pump.fun")
        secs = 5 * 2 ** k
        _set(note=f"pump.fun 叫我们慢一点（{'HTTP ' + str(status) if status else '连接失败'}），等 {secs} 秒再继续")
        if _stop.wait(secs):
            raise RuntimeError("已停止")
    raise RuntimeError("连不上 pump.fun")


GET: Callable[[str], Any] = _get


def _num(v: Any) -> float | None:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if x == x and abs(x) != float("inf") else None


def _secs(v: Any) -> int | None:
    x = _num(v)
    if x is not None:
        return round(x / 1000 if x > 1e12 else x)
    try:
        return round(datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def _mint(p: Any) -> str:
    if not isinstance(p, dict):
        return ""
    for k in ("coinMint", "mint", "token_mint", "tokenMint", "tokenAddress", "address"):
        if p.get(k):
            return str(p[k])
    return ""


def _key(m: str) -> str:
    return m.lower() if m.startswith("0x") else m


def _is_coin(p: Any) -> bool:
    return (isinstance(p, dict) and not p.get("perp") and not p.get("prediction") and not p.get("isNative")
            and p.get("assetClass") in (None, "", "ASSET_CLASS_TOKEN"))


def _wait(secs: float) -> None:
    if _stop.wait(secs):
        raise RuntimeError("已停止")


def _portfolio(who: str, report: Callable[[str], None]) -> tuple[list[dict[str, Any]], bool]:
    rows: list[dict[str, Any]] = []
    for page in range(MAX_PAGES + 1):
        if page >= MAX_PAGES:
            return rows, True
        q = urllib.parse.urlencode({"filter": "ALL", "sortBy": "RECENCY", "pageSize": PAGE_SIZE, "page": page})
        data: Any = None
        lst: list[Any] = []
        for i in range(len(RETRY_EMPTY) + 1):
            try:
                data = GET(f"{API}/user-portfolio/{who}/public?{q}")
            except HttpError as exc:
                if page == 0 and exc.status in (400, 404):
                    raise RuntimeError("pump.fun 找不到这个地址的帐号") from exc
                raise
            lst = data.get("positions") if isinstance(data, dict) else None
            if lst or i >= len(RETRY_EMPTY):
                break
            report(f"pump.fun 持仓第 {page + 1} 页是空的，{RETRY_EMPTY[i]} 秒后再问")
            _wait(RETRY_EMPTY[i])
        if not isinstance(lst, list):
            raise RuntimeError("pump.fun 回的持仓清单格式不对（没有 positions），这次不存")
        if not lst:
            raise RuntimeError("pump.fun 这次没回他的持仓（连问 4 次都是空的），这次不存，下次再算" if page == 0
                               else f"pump.fun 持仓读到第 {page + 1} 页断了（连问 4 次都是空的），这次不存，下次再算")
        if not any(_mint(p) for p in lst):
            raise RuntimeError("pump.fun 回的持仓数据格式变了（找不到币的地址），这次不存")
        rows.extend(p for p in lst if isinstance(p, dict))
        report(f"读持仓第 {page + 1} 页（{len(rows)} 颗）")
        if not ((data.get("summary") or {}).get("hasMore")):
            break
    return rows, False


def _overview(addr: str) -> dict[str, Any]:
    try:
        ov = GET(f"{API}/users/{addr}/overview")
    except HttpError as exc:
        if exc.status in (400, 404):
            raise RuntimeError("pump.fun 找不到这个地址的帐号") from exc
        raise
    prof = (ov.get("profile") if isinstance(ov, dict) else None) or {}
    if not (prof.get("userId") or (isinstance(ov, dict) and ov.get("userId"))):
        raise RuntimeError("pump.fun 找不到这个地址的帐号")
    return prof


def calc_one(it: dict[str, Any], report: Callable[[str], None] = lambda _t: None) -> dict[str, Any]:
    address = str(it.get("address") or "")
    cas = [str(c) for c in (it.get("cas") or [])]
    owner = address if B58.match(address) else ""
    prof: dict[str, Any] = {}
    if owner:
        prof = _overview(owner)
    rows, partial = _portfolio(address, report)
    if not owner:
        owner = next((str(p.get("walletAddress")) for p in rows if B58.match(str(p.get("walletAddress") or ""))), "")
        if not owner:
            raise RuntimeError("pump.fun 找不到这个地址的帐号")
        prof = _overview(owner)
    name = str(prof.get("username") or prof.get("userName") or "")
    handles = [str(h) for h in (it.get("handles") or [])]
    renamed = "／".join(handles) if handles and name.lower() not in {h.lower() for h in handles} else ""
    report(f"算 {len(rows)} 颗币的盈亏")
    by_mint: dict[str, dict[str, Any]] = {}
    for p in rows:
        m = _mint(p)
        if _is_coin(p) and m and _key(m) not in by_mint:
            by_mint[_key(m)] = p
    total = realized = cost = dropped = 0.0
    coins = wins = untrusted = trades = 0
    oldest: int | None = None
    bad: set[str] = set()
    for k, p in by_mint.items():
        trades += max(0, int(_num(p.get("tradeCount")) or 0))
        ts = _secs(p.get("openedAt"))
        if ts and (oldest is None or ts < oldest):
            oldest = ts
        v = _num(p.get("pnlUsd"))
        bought = _num(p.get("amountBoughtUsd"))
        c = bought if bought is not None else (_num(p.get("costBasisUsd")) or 0.0)
        if v is None or (not v and not c > 0):
            continue
        if p.get("hasUntrustedUsdBasis") or v < -(max(c, 0) * BAD_LOSS + BAD_SLACK):
            bad.add(k)
            untrusted += 1
            dropped += v
            continue
        coins += 1
        total += v
        realized += _num(p.get("realizedPnlUsd")) or 0.0
        cost += c
        wins += v > 0
    if rows and not by_mint:
        raise RuntimeError("pump.fun 回的持仓里没有一般的币（只有合约或预测），这次不存")
    lib = []
    for ca in cas:
        p = None if _key(ca) in bad else by_mint.get(_key(ca))
        if p and _num(p.get("pnlUsd")) is not None:
            lib.append({"ca": ca, "pnl": _num(p.get("pnlUsd")), "realized": _num(p.get("realizedPnlUsd")), "cost": _num(p.get("costBasisUsd"))})
    return {"chain": it.get("chain"), "address": address, "handle": name, "wallet": owner, "total": total, "realized": realized,
            "cost": cost, "coins": coins, "wins": wins, "untrusted": untrusted, "droppedUsd": dropped, "trades": trades,
            "since": oldest, "partial": partial, "lib": lib, "renamed": renamed}


def _set(**kw: Any) -> None:
    with _lock:
        _job.update(kw)


def snapshot() -> dict[str, Any]:
    with _lock:
        return dict(_job)


def _flush(queue: list[dict[str, Any]]) -> None:
    while queue:
        batch, queue[:] = queue[:50], queue[50:]
        r = wl.pump_sync_import({"results": batch})
        with _lock:
            _job["saved"] = _job.get("saved", 0) + int(r.get("saved") or 0)
            _job["coins"] = _job.get("coins", 0) + int(r.get("coins") or 0)
            _job["renamed"] = _job.get("renamed", 0) + len(r.get("renamed") or [])


def _run(items: list[dict[str, Any]]) -> None:
    queue: list[dict[str, Any]] = []
    stop_reason = ""
    try:
        for i, it in enumerate(items):
            if _stop.is_set():
                stop_reason = "已停止。算好的都存了，下次按会从没算的接着算。"
                break
            who = (it.get("handles") or [""])[0]
            _set(current=f"第 {i + 1}／{len(items)} 位 {who}", note="")
            try:
                res = calc_one(it, lambda t, w=who, n=i: _set(note=t, current=f"第 {n + 1}／{len(items)} 位 {w}"))
                ok = True
            except Blocked as exc:
                stop_reason = f"停下来了：{exc}。算好的都存了。"
                break
            except Exception as exc:
                if _stop.is_set():
                    stop_reason = "已停止。算好的都存了，下次按会从没算的接着算。"
                    break
                res = {"chain": it.get("chain"), "address": it.get("address"), "handle": who, "error": str(exc)[:200]}
                ok = False
            queue.append(res)
            with _lock:
                _job["done"] += 1
                _job["ok" if ok else "failed"] += 1
            if len(queue) >= FLUSH_EVERY:
                _flush(queue)
        _flush(queue)
    except Exception as exc:
        stop_reason = f"出错停下来了：{str(exc)[:200]}"
    finally:
        with _lock:
            _job.update(running=False, finished=int(time.time()), current="", note="",
                        message=stop_reason or f"算完了：成功 {_job.get('ok', 0)} 位、失败 {_job.get('failed', 0)} 位。")


def start(payload: dict[str, Any]) -> dict[str, Any]:
    everyone = bool(payload.get("all"))
    auto = bool(payload.get("auto"))
    with _lock:
        if _job.get("running"):
            return {"ok": True, "already": True, "job": dict(_job)}
    lst = wl.pump_sync_list({"all": everyone, "hours": AUTO_HOURS if auto else 0})
    items = lst.get("items") or []
    with _lock:
        if _job.get("running"):
            return {"ok": True, "already": True, "job": dict(_job)}
        _stop.clear()
        _job.clear()
        _job.update(running=bool(items), all=everyone, auto=auto, total=len(items), done=0, ok=0, failed=0, saved=0, coins=0, renamed=0,
                    started=int(time.time()), finished=0 if items else int(time.time()), current="", note="",
                    message="" if items else f"没有要算的（{lst.get('staleHours')} 小时内都算过了）。")
        job = dict(_job)
    if items:
        threading.Thread(target=_run, args=(items,), name="pump-pnl-run", daemon=True).start()
    return {"ok": True, "job": job}


def _auto_last() -> dict[str, Any]:
    with wl.LOCK:
        conn = wl.connect()
        try:
            value = wl._state_get(conn, AUTO_KEY)
        finally:
            conn.close()
    return value if isinstance(value, dict) else {}


def _auto_put(value: dict[str, Any]) -> None:
    with wl.LOCK:
        conn = wl.connect()
        try:
            wl._state_put(conn, AUTO_KEY, value)
            conn.commit()
        finally:
            conn.close()


def auto_info() -> dict[str, Any]:
    try:
        last = _auto_last()
    except Exception:
        last = {}
    return {"hour": AUTO_HOUR, "hours": AUTO_HOURS, "last": last}


def auto_if_due(now: float | None = None) -> dict[str, Any] | None:
    now = time.time() if now is None else now
    if int(wl._local_time(now, "%H")) < AUTO_HOUR:
        return None
    today = wl._local_time(now, "%Y-%m-%d")
    if _auto_last().get("date") == today:
        return None
    with _lock:
        if _job.get("running"):
            return None
    res = start({"auto": True})
    job = res.get("job") or {}
    if res.get("already"):
        return None
    _auto_put({"date": today, "at": int(now), "total": int(job.get("total") or 0)})
    return res


def handle(path: str, payload: dict[str, Any]) -> dict[str, Any]:
    if path == "/api/pump/run":
        return start(payload)
    if path == "/api/pump/run-stop":
        _stop.set()
        return {"ok": True, "job": snapshot()}
    if path == "/api/pump/run-status":
        return {"ok": True, "job": snapshot(), "auto": auto_info()}
    raise ValueError("找不到此 API")
