from __future__ import annotations

import json
import math
import statistics
import threading
import time
import urllib.error
import urllib.request
from collections import Counter
from typing import Any, Callable

import wallet_library as wl

PATHS = {"/api/upstream/start", "/api/upstream/status", "/api/upstream/stop", "/api/upstream/result", "/api/upstream/add"}
LEAD_MIN, LEAD_MAX = 10, 1800
MAX_WINS, MAX_LOSSES = 8, 6
WIN_USD, WIN_ROI = 300.0, 1.0
MIN_BUY_USD = 30.0
LOOKBACK_DAYS = 60
MIN_HITS = 2
SOL_MAX_WINS, SOL_MAX_LOSSES = 6, 4
SOL_MAX_TX = 40
SOL_SIG_PAGES = 3
SOL_TX_GAP = 1.3
TOP_LIMIT = 100
EVM_CHUNK = 1000
EVM_MAX_BLOCKS = 20000
EVM_MAX_TX = 800
RPC_PAUSE = 0.35
RETRY_WAIT = 30.0
MAX_RETRIES = 5
GMGN_WAIT = 90
SHOW_ROWS = 80
TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
ZERO = "0x" + "0" * 40
EVM_RPCS = {"BSC": ("https://rpc-bsc.48.club", "https://bsc-dataseed.bnbchain.org", "https://bsc-mainnet.public.blastapi.io",
                    "https://bsc-rpc.publicnode.com"),
            "Robinhood": ("https://rpc.mainnet.chain.robinhood.com", "https://robinhood-rpc.publicnode.com"),
            "Elysium": ("https://rpc.elysium.kinetiq.xyz",),
            "X Layer": ("https://xlayer-rpc.publicnode.com", "https://rpc.xlayer.tech")}
EVM_LOG_RPCS = {"BSC": ("https://rpc-bsc.48.club", "https://bsc-mainnet.public.blastapi.io"),
                "Robinhood": EVM_RPCS["Robinhood"], "Elysium": EVM_RPCS["Elysium"],
                "X Layer": ("https://xlayer-rpc.publicnode.com",)}
EVM_LOG_DAYS = 6
SOL_TX_RPC = "https://api.mainnet-beta.solana.com"
SOL_FAST_RPC = "https://solana-rpc.publicnode.com"
SOL_SIG_RPC = (SOL_TX_RPC,)
CHAINS = ("BSC", "Solana", "Elysium", "Robinhood")
RULE = (f"找上游：挑他近 {LOOKBACK_DAYS} 天已实现赚 ≥${WIN_USD:,.0f} 而且至少翻倍的币（最多 {MAX_WINS} 颗，Solana {SOL_MAX_WINS} 颗），"
        f"加上最近亏钱的币（最多 {MAX_LOSSES} 颗，Solana {SOL_MAX_LOSSES} 颗）当对照；"
        f"每颗币用公开节点抓他第一次买之前 {LEAD_MIN} 秒～{LEAD_MAX // 60} 分钟的买家（Solana 每颗最多读离他最近的 {SOL_MAX_TX} 笔交易、"
        f"BSC、Elysium 这些 EVM 链 {EVM_MAX_TX} 笔；交易太多的币链上只看得到他买之前一小段，再用 GMGN 这颗币赚最多的前 {TOP_LIMIT} 名补，看他们第一次持有的时间；"
        f"BSC 免费节点的转帐日志只留约 {EVM_LOG_DAYS} 天，更早买的币只看这前 {TOP_LIMIT} 名）。"
        f"在 ≥{MIN_HITS} 颗赚钱的币都比他早买的地址才列出来。"
        "可信度：高＝≥3 颗赚钱的币先买、亏钱的币一颗都没先买；中＝先买赚钱币的比例比亏钱币高；低＝亏钱的币也常先买（什么都早买的人）。"
        "只代表买的时间在他前面，不代表是同一个人、也不代表他真的在跟；跟他有资金往来的只说「相关」。")
SCHEMA = """
CREATE TABLE IF NOT EXISTS upstream_scans (
  id INTEGER PRIMARY KEY AUTOINCREMENT, chain TEXT NOT NULL, address TEXT NOT NULL,
  started_at INTEGER, finished_at INTEGER, status TEXT DEFAULT '', result TEXT DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_upstream_scans_wallet ON upstream_scans(chain, address, id);
CREATE TABLE IF NOT EXISTS upstream_links (
  chain TEXT NOT NULL, address TEXT NOT NULL, target TEXT NOT NULL, scan_id INTEGER,
  wins INTEGER, losses INTEGER, lead_median INTEGER, added_at INTEGER,
  PRIMARY KEY (chain, address, target)
);
"""

_lock = threading.Lock()
_stop = threading.Event()
_job: dict[str, Any] = {"running": False}


class Skip(RuntimeError):
    pass


class NoHistory(Skip):
    pass


def _range_error(msg: str) -> bool:
    return not any(k in msg for k in ("限流", "HTTP", "Error", "Timeout", "header not found", "missing trie"))


def _gmgn(path: str, query: dict[str, Any], weight: float) -> Any:
    import smart_money

    t = smart_money.tracker()
    if t is None:
        raise RuntimeError("聪明钱收集没开（GMGN 限流器不在），先不查")
    for attempt in range(MAX_RETRIES + 1):
        try:
            return t.gmgn.call(path, query, weight, max_wait=GMGN_WAIT)
        except Exception as exc:
            if wl._rate_limited(exc) and attempt < MAX_RETRIES and not _stop.is_set():
                _job["note"] = f"GMGN 限流，{int(RETRY_WAIT)} 秒后再试"
                _stop.wait(RETRY_WAIT)
                continue
            raise
    raise RuntimeError("GMGN 一直限流")


CLI: Callable[[list[str]], Any] | None = None


def _gmgn_holdings(slug: str, address: str, order_by: str, direction: str) -> list[dict[str, Any]]:
    if CLI is None:
        raise RuntimeError("本机服务没接上 gmgn-cli（GMGN 持仓要私钥签名），重启本机服务再试")
    data = CLI(["portfolio", "holdings", "--chain", slug, "--wallet", address, "--limit", "50", "--order-by", order_by,
                "--direction", direction, "--hide-closed", "false", "--hide-airdrop", "true", "--hide-abnormal", "false"])
    if isinstance(data, dict) and isinstance(data.get("holdings"), list):
        return [x for x in data["holdings"] if isinstance(x, dict)]
    return wl._gmgn_list(data)


def _gmgn_first_buy(slug: str, address: str, token: str) -> tuple[int, str] | None:
    best: tuple[int, str] | None = None
    cursor = None
    for _page in range(3):
        query = {"chain": slug, "wallet_address": address, "token_address": token, "type": "buy", "limit": 50}
        if cursor:
            query["cursor"] = cursor
        data = _gmgn("/v1/user/wallet_activity", query, 3)
        acts = (data or {}).get("activities") if isinstance(data, dict) else data
        for it in acts or []:
            if not isinstance(it, dict) or str(it.get("event_type") or it.get("type") or "").lower() != "buy":
                continue
            ts, tx = int(wl.num(it.get("timestamp")) or 0), str(it.get("tx_hash") or "")
            if ts and tx and (best is None or ts < best[0]):
                best = (ts, tx)
        cursor = data.get("next") if isinstance(data, dict) else None
        if not cursor or len(acts or []) < 50:
            break
    return best


def _gmgn_top_traders(slug: str, token: str) -> list[dict[str, Any]]:
    data = _gmgn("/v1/market/token_top_traders", {"chain": slug, "address": token, "limit": TOP_LIMIT, "order_by": "profit", "direction": "desc"}, 5)
    return wl._gmgn_list(data)


HOLDINGS: Callable[[str, str, str, str], list[dict[str, Any]]] = _gmgn_holdings
GMGN_FIRST_BUY: Callable[[str, str, str], tuple[int, str] | None] = _gmgn_first_buy
TOP_TRADERS: Callable[[str, str], list[dict[str, Any]]] = _gmgn_top_traders


def top_trader_buyers(chain: str, rows: list[dict[str, Any]], wallet: str, t_buy: int) -> dict[str, int]:
    out: dict[str, int] = {}
    for w in rows:
        if not isinstance(w, dict) or int(wl.num(w.get("addr_type")) or 0) != 0:
            continue
        tags = {str(x).lower() for x in (w.get("tags") or []) + (w.get("maker_token_tags") or [])}
        if "transfer_in" in tags:
            continue
        a = wl.norm(chain, str(w.get("address") or ""))
        start = int(wl.num(w.get("start_holding_at")) or 0)
        if a and a != wallet and start and LEAD_MIN <= t_buy - start <= LEAD_MAX:
            out[a] = t_buy - start
    return out


def local_first_buy(conn: Any, slug: str, address: str, token: str) -> tuple[int, str] | None:
    best = None
    for table in ("sm_trades", "sm_trades_archive"):
        if not wl._has_table(conn, table):
            continue
        row = conn.execute(f"SELECT ts, tx FROM {table} WHERE chain=? AND maker=? AND token=? AND side='buy' ORDER BY ts LIMIT 1",
                           (slug, address, token)).fetchone()
        if row and row[1] and (best is None or row[0] < best[0]):
            best = (int(row[0]), str(row[1]))
    return best


def _post(url: str, body: Any, timeout: int = 40) -> Any:
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), method="POST",
                                 headers={"Content-Type": "application/json", "Accept": "application/json", "User-Agent": "WalletScout/1.1"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _pause() -> None:
    if _stop.wait(RPC_PAUSE):
        raise RuntimeError("已停止")


def rpc_batch(urls: tuple[str, ...], calls: list[tuple[str, list[Any]]], tries: int = 3) -> tuple[list[Any], str]:
    body = [{"jsonrpc": "2.0", "id": i + 1, "method": m, "params": p} for i, (m, p) in enumerate(calls)]
    last = ""
    for attempt in range(tries):
        retry = False
        for url in urls:
            if _stop.is_set():
                raise RuntimeError("已停止")
            host = url.split("/")[2]
            try:
                data = _post(url, body if len(body) > 1 else body[0])
            except urllib.error.HTTPError as exc:
                last, retry = f"{host} HTTP {exc.code}", retry or exc.code in (408, 425, 429, 500, 502, 503, 504)
                continue
            except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
                last, retry = f"{host} {type(exc).__name__}", True
                continue
            items = data if isinstance(data, list) else [data]
            if any(isinstance(x, dict) and (x.get("error") or {}).get("code") in (429, -32005) for x in items):
                last, retry = f"{host} 限流", True
                continue
            if len(body) == 1:
                x = items[0] if isinstance(items[0], dict) else {}
                if x.get("error"):
                    last = f"{host} {str((x.get('error') or {}).get('message') or '')[:80]}"
                    continue
                return [x.get("result")], url
            byid = {x.get("id"): x for x in items if isinstance(x, dict)}
            if not any("result" in x for x in byid.values()):
                last = f"{host} 批量查找失败"
                continue
            return [byid[i + 1].get("result") if isinstance(byid.get(i + 1), dict) else None for i in range(len(body))], url
        if not retry or attempt + 1 >= tries:
            break
        if _stop.wait(3 * (attempt + 1)):
            raise RuntimeError("已停止")
    raise Skip(f"公开节点读不到：{last}")


def rpc(urls: tuple[str, ...], method: str, params: list[Any]) -> Any:
    return rpc_batch(urls, [(method, params)])[0][0]


def _hex(n: int) -> str:
    return hex(int(n))


def rpc_any(urls: tuple[str, ...], method: str, params: list[Any]) -> tuple[Any, str]:
    last = "都回空"
    for url in urls:
        try:
            res = rpc((url,), method, params)
        except Skip as exc:
            last = str(exc)
            continue
        if res is not None:
            return res, url
    return None, last


def scan_evm(chain: str, token: str, tx_hash: str, wallet: str) -> dict[str, Any]:
    token, wallet = token.lower(), wallet.lower()
    receipt, got = rpc_any(EVM_RPCS[chain], "eth_getTransactionReceipt", [tx_hash])
    if not receipt or not receipt.get("blockNumber"):
        raise Skip(f"节点查不到他买进的那笔交易（{got}）")
    urls = (got, *[u for u in EVM_RPCS[chain] if u != got])
    b = int(receipt["blockNumber"], 16)

    def block_ts(n: int) -> int:
        blk, _ = rpc_any(urls, "eth_getBlockByNumber", [_hex(n), False])
        if not blk:
            raise Skip("节点读不到区块时间")
        return int(blk["timestamp"], 16)

    t_buy = block_ts(b)
    probe = max(1, b - 4000)
    bt = max(0.2, (t_buy - block_ts(probe)) / max(1, b - probe))
    start = max(1, b - min(EVM_MAX_BLOCKS, int((LEAD_MAX + 60) / bt) + 1))
    t_start = block_ts(start)

    def ts_of(n: int) -> float:
        return t_start + (n - start) * (t_buy - t_start) / max(1, b - start)

    logs, used, last, pruned = None, "", "", False
    for url in EVM_LOG_RPCS[chain]:
        got: list[dict[str, Any]] = []
        chunk, frm, ok = EVM_CHUNK, start, True
        while frm <= b:
            to = min(b, frm + chunk - 1)
            try:
                part = rpc((url,), "eth_getLogs", [{"address": token, "topics": [TRANSFER], "fromBlock": _hex(frm), "toBlock": _hex(to)}])
            except Skip as exc:
                msg = str(exc)
                if "header not found" in msg or "missing trie" in msg:
                    pruned = True
                if chunk > 125 and _range_error(msg):
                    chunk //= 2
                    continue
                ok, last = False, msg
                break
            got += part or []
            frm = to + 1
            _pause()
        if ok and any(int(x.get("blockNumber") or "0x0", 16) == b for x in got):
            logs, used = got, url
            break
        last = last or "节点对这段区块没回日志"
    if logs is None:
        if pruned:
            raise NoHistory(f"免费节点的转帐日志只留约 {EVM_LOG_DAYS} 天，他 {(time.time() - t_buy) / 86400:.0f} 天前买的")
        raise Skip(f"读不到代币转帐日志：{last}")
    per_tx: dict[str, dict[str, int]] = {}
    block_of: dict[str, int] = {}
    for log in logs:
        topics = log.get("topics") or []
        n = int(log.get("blockNumber") or "0x0", 16)
        if len(topics) < 3 or n >= b:
            continue
        amount = int(log.get("data") or "0x0", 16) if str(log.get("data") or "0x") not in ("0x", "") else 0
        if not amount:
            continue
        src, dst = "0x" + topics[1][-40:].lower(), "0x" + topics[2][-40:].lower()
        tx = str(log.get("transactionHash") or "").lower()
        d = per_tx.setdefault(tx, {})
        d[src] = d.get(src, 0) - amount
        d[dst] = d.get(dst, 0) + amount
        block_of[tx] = n
    window = [tx for tx in per_tx if LEAD_MIN <= t_buy - ts_of(block_of[tx]) <= LEAD_MAX]
    window.sort(key=lambda tx: -block_of[tx])
    truncated = len(window) > EVM_MAX_TX
    window = window[:EVM_MAX_TX]
    addrs = sorted({a for tx in window for a in per_tx[tx]} - {ZERO, token})
    code: dict[str, bool] = {}
    for i in range(0, len(addrs), 40):
        part = addrs[i:i + 40]
        res, _ = rpc_batch((used, *[u for u in urls if u != used]), [("eth_getCode", [a, "latest"]) for a in part])
        for a, c in zip(part, res):
            if isinstance(c, str):
                c = c.lower()
                code[a] = not (c in ("0x", "0x0", "") or c.startswith("0xef0100"))
        _pause()
    buyers: dict[str, int] = {}
    for tx in window:
        d = per_tx[tx]
        if not any(v < 0 and code.get(a) for a, v in d.items()):
            continue
        lead = int(round(t_buy - ts_of(block_of[tx])))
        for a, v in d.items():
            if v > 0 and code.get(a) is False and a != wallet and a not in (ZERO, token):
                buyers[a] = max(buyers.get(a, 0), lead)
    coverage = LEAD_MAX if not truncated else (int(round(t_buy - ts_of(block_of[window[-1]]))) if window else 0)
    return {"buyers": buyers, "t": t_buy, "txs": len(window), "truncated": truncated, "coverage": coverage, "provider": used.split("/")[2]}


_sol_last = [0.0]


def _sol_wait() -> None:
    gap = _sol_last[0] + SOL_TX_GAP - time.time()
    if gap > 0 and _stop.wait(gap):
        raise RuntimeError("已停止")
    _sol_last[0] = time.time()


def sol_transactions(sigs: list[str]) -> tuple[list[Any], str]:
    out: list[Any] = [None] * len(sigs)
    opt = {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 1}
    used: list[str] = []
    i = 0
    while i < len(sigs):
        try:
            res, _ = rpc_batch((SOL_FAST_RPC,), [("getTransaction", [sigs[i], opt])], tries=1)
        except Skip:
            break
        if not isinstance(res[0], dict):
            break
        out[i] = res[0]
        i += 1
        _job["txsParsed"] = _job.get("txsParsed", 0) + 1
        if SOL_FAST_RPC not in used:
            used.append(SOL_FAST_RPC)
        if _stop.wait(0.12):
            raise RuntimeError("已停止")
    fails = 0
    while i < len(sigs) and fails < 3:
        _sol_wait()
        try:
            res, _ = rpc_batch((SOL_TX_RPC,), [("getTransaction", [sigs[i], opt])], tries=1)
        except Skip:
            fails += 1
            if _stop.wait(12):
                raise RuntimeError("已停止")
            continue
        fails = 0
        out[i] = res[0]
        i += 1
        _job["txsParsed"] = _job.get("txsParsed", 0) + 1
        if SOL_TX_RPC not in used:
            used.append(SOL_TX_RPC)
    return out, "、".join(u.split("/")[2] for u in used)


def scan_sol(token: str, sig: str, wallet: str, ts_hint: int) -> dict[str, Any]:
    t_buy = int(ts_hint or 0)
    if not t_buy:
        tx0 = sol_transactions([sig])[0][0]
        t_buy = int((tx0 or {}).get("blockTime") or 0)
    if not t_buy:
        raise Skip("查不到他买进的时间")
    sigs: list[tuple[int, str]] = []
    before, reached = sig, False
    for _page in range(SOL_SIG_PAGES):
        batch = rpc(SOL_SIG_RPC, "getSignaturesForAddress", [token, {"limit": 1000, "before": before}]) or []
        if not batch:
            reached = True
            break
        for s in batch:
            bt = s.get("blockTime")
            if bt is None or s.get("err"):
                continue
            lead = t_buy - int(bt)
            if LEAD_MIN <= lead <= LEAD_MAX:
                sigs.append((lead, s["signature"]))
        oldest = batch[-1].get("blockTime")
        if oldest is not None and t_buy - int(oldest) > LEAD_MAX:
            reached = True
            break
        if len(batch) < 1000:
            reached = True
            break
        if len(sigs) > SOL_MAX_TX:
            break
        before = batch[-1]["signature"]
        _pause()
    sigs.sort()
    truncated = (not reached) or len(sigs) > SOL_MAX_TX
    sigs = sigs[:SOL_MAX_TX]
    txs, provider = sol_transactions([s for _, s in sigs])
    rows: list[tuple[int, dict[str, float], set[str]]] = []
    owners: Counter[str] = Counter()
    read_leads = [lead for (lead, _s), tx in zip(sigs, txs) if tx is not None]
    if len(read_leads) < len(sigs):
        truncated = True
    for (lead, _s), tx in zip(sigs, txs):
        if not isinstance(tx, dict) or (tx.get("meta") or {}).get("err"):
            continue
        meta = tx.get("meta") or {}
        pre: dict[str, float] = {}
        post: dict[str, float] = {}
        for src, dst in ((meta.get("preTokenBalances"), pre), (meta.get("postTokenBalances"), post)):
            for bal in src or []:
                if bal.get("mint") == token and bal.get("owner"):
                    amt = wl.num((bal.get("uiTokenAmount") or {}).get("uiAmountString")) or 0.0
                    dst[bal["owner"]] = dst.get(bal["owner"], 0.0) + amt
        deltas = {o: post.get(o, 0.0) - pre.get(o, 0.0) for o in set(pre) | set(post)}
        deltas = {o: v for o, v in deltas.items() if abs(v) > 0}
        keys = ((tx.get("transaction") or {}).get("message") or {}).get("accountKeys") or []
        signers = {k.get("pubkey") for k in keys if isinstance(k, dict) and k.get("signer")}
        owners.update(deltas.keys())
        rows.append((lead, deltas, signers))
    frequent = {o for o, n in owners.items() if len(rows) >= 8 and n >= 0.3 * len(rows)}
    buyers: dict[str, int] = {}
    for lead, deltas, signers in rows:
        signed = [o for o in deltas if o in signers]
        picks = [o for o in signed if deltas[o] > 0] if signed else [o for o, v in deltas.items() if v > 0 and o not in frequent]
        for o in picks:
            if o != wallet and o not in frequent:
                buyers[o] = max(buyers.get(o, 0), lead)
    coverage = LEAD_MAX if not truncated else (max(read_leads) if read_leads else 0)
    return {"buyers": buyers, "t": t_buy, "txs": len(rows), "truncated": truncated, "coverage": coverage, "provider": provider}


def _scan(chain: str, token: str, tx: str, wallet: str, ts_hint: int) -> dict[str, Any]:
    return scan_sol(token, tx, wallet, ts_hint) if chain == "Solana" else scan_evm(chain, token, tx, wallet)


SCAN: Callable[[str, str, str, str, int], dict[str, Any]] = _scan


def _token_of(row: dict[str, Any]) -> dict[str, Any]:
    token = row.get("token") if isinstance(row.get("token"), dict) else {}
    return token


def pick_tokens(desc: list[dict[str, Any]], asc: list[dict[str, Any]], chain: str, now: int) -> list[dict[str, Any]]:
    cutoff = now - LOOKBACK_DAYS * 86400
    seen: dict[str, dict[str, Any]] = {}
    for row in [*desc, *asc]:
        token = _token_of(row)
        ca = wl.norm(chain, token.get("address") or token.get("token_address") or row.get("token_address") or "")
        start = int(wl.num(row.get("start_holding_at")) or 0)
        cost = wl.num(row.get("history_bought_cost")) or 0.0
        if not ca or ca in seen or start < cutoff or cost < MIN_BUY_USD:
            continue
        realized = wl.num(row.get("realized_profit")) or 0.0
        total = wl.num(row.get("total_profit"))
        total = realized if total is None else total
        open_ts = int(wl.num(token.get("open_timestamp")) or wl.num(token.get("creation_timestamp")) or 0)
        win = realized >= max(WIN_USD, WIN_ROI * cost)
        seen[ca] = {"ca": ca, "symbol": str(token.get("symbol") or "?")[:40], "kind": "win" if win else "loss" if total < 0 else "other",
                    "realized": round(realized, 2), "total": round(total, 2), "cost": round(cost, 2),
                    "roi": round(realized / cost, 2) if cost else None, "start": start, "open": open_ts or None}
    max_wins, max_losses = (SOL_MAX_WINS, SOL_MAX_LOSSES) if chain == "Solana" else (MAX_WINS, MAX_LOSSES)
    wins = sorted((t for t in seen.values() if t["kind"] == "win"), key=lambda t: -t["realized"])[:max_wins]
    losses = sorted((t for t in seen.values() if t["kind"] == "loss"), key=lambda t: -t["start"])[:max_losses]
    return wins + losses


def _logc(n: int, k: int) -> float:
    return math.lgamma(n + 1) - math.lgamma(k + 1) - math.lgamma(n - k + 1)


def hyper_sf(k: int, n_all: int, k_all: int, n: int) -> float:
    if n <= 0 or k <= 0:
        return 1.0
    total = 0.0
    for i in range(k, min(k_all, n) + 1):
        if n - i > n_all - k_all:
            continue
        total += math.exp(_logc(k_all, i) + _logc(n_all - k_all, n - i) - _logc(n_all, n))
    return min(1.0, total)


def confidence(k: int, wins: int, l: int, losses: int) -> str:
    rate_w = k / wins if wins else 0.0
    rate_l = l / losses if losses else 0.0
    if k >= 3 and l == 0:
        return "high"
    if k >= MIN_HITS and (losses == 0 or rate_l < rate_w):
        return "mid"
    return "low"


def aggregate(tokens: list[dict[str, Any]]) -> dict[str, Any]:
    done = [t for t in tokens if t.get("scanned")]
    wins = [t for t in done if t["kind"] == "win"]
    losses = [t for t in done if t["kind"] == "loss"]
    hits: dict[str, dict[str, list[tuple[str, int]]]] = {}
    for t in done:
        for a, lead in (t.get("buyers") or {}).items():
            hits.setdefault(a, {"win": [], "loss": []})[t["kind"]].append((t["symbol"], int(lead)))
    rank = {"high": 0, "mid": 1, "low": 2}
    out = []
    for a, h in hits.items():
        k, l = len(h["win"]), len(h["loss"])
        if k < MIN_HITS:
            continue
        leads = [x[1] for x in h["win"] + h["loss"]]
        out.append({"address": a, "wins": k, "losses": l, "winTokens": [x[0] for x in h["win"]], "lossTokens": [x[0] for x in h["loss"]],
                    "leadMedian": int(statistics.median(leads)), "leadMin": min(leads), "leadMax": max(leads),
                    "chance": round(hyper_sf(k, len(done), len(wins), k + l), 4), "confidence": confidence(k, len(wins), l, len(losses))})
    out.sort(key=lambda c: (rank[c["confidence"]], -c["wins"], c["losses"], c["leadMedian"]))
    return {"candidates": out, "scannedWins": len(wins), "scannedLosses": len(losses), "distinctBuyers": len(hits)}


def annotate(conn: Any, chain: str, target: str, cands: list[dict[str, Any]]) -> None:
    chains = wl.same_wallet_chains(chain)
    qs = ",".join("?" * len(chains))
    slug = wl.GMGN_SLUG.get(chain, "")
    sm = wl._has_table(conn, "sm_wallets")
    for c in cands:
        a = c["address"]
        rows = conn.execute(f"SELECT * FROM wallets WHERE address=? AND chain IN ({qs})", (a, *chains)).fetchall()
        labels: list[str] = []
        for r in rows:
            labels += [x for x in wl.effective_labels(r) if x not in labels]
        labels += [x for x in sorted(wl.pattern_labels(conn, chain, a)) if x not in labels]
        c["inLibrary"] = bool(rows)
        c["name"] = next((r["name"] for r in rows if r["name"]), "")
        c["labels"] = labels
        c["avoid"] = any(wl.LABEL_GROUP.get(x) == "avoid" for x in labels)
        c["related"] = bool(conn.execute(
            f"SELECT 1 FROM relations WHERE chain IN ({qs}) AND ((src=? AND dst=?) OR (src=? AND dst=?)) LIMIT 1",
            (*chains, a, target, target, a)).fetchone())
        c["tracked"] = bool(sm and conn.execute("SELECT 1 FROM sm_wallets WHERE chain=? AND address=? AND watch=1", (slug, a)).fetchone())


def _db(fn: Callable[[Any], Any]) -> Any:
    with wl.LOCK:
        conn = wl.connect()
        try:
            conn.executescript(SCHEMA)
            out = fn(conn)
            conn.commit()
            return out
        finally:
            conn.close()


def _run(chain: str, address: str, scan_id: int) -> None:
    slug = wl.GMGN_SLUG[chain]
    now = int(time.time())
    _job.update(phase="holdings", note="向 GMGN 拿他的持仓（含已卖光的）")
    desc = HOLDINGS(slug, address, "realized_profit", "desc")
    asc = HOLDINGS(slug, address, "total_profit", "asc")
    tokens = pick_tokens(desc, asc, chain, now)
    wins = [t for t in tokens if t["kind"] == "win"]
    _job.update(tokensTotal=len(tokens), tokensDone=0, wins=len(wins), losses=len(tokens) - len(wins))
    result: dict[str, Any] = {"chain": chain, "address": address, "rule": RULE, "tokens": [], "candidates": [], "message": ""}
    if not wins:
        result["message"] = f"近 {LOOKBACK_DAYS} 天没有已实现赚 ≥${WIN_USD:,.0f} 而且至少翻倍的币，找不到可以比对的"
        result["tokens"] = tokens
        _finish(scan_id, "done", result)
        return
    for t in tokens:
        if _stop.is_set():
            break
        _job.update(phase="scan", current=t["symbol"], note=f"找他买 {t['symbol']} 之前的买家")
        try:
            with wl.LOCK:
                conn = wl.connect()
                try:
                    first = local_first_buy(conn, slug, address, t["ca"])
                finally:
                    conn.close()
            if first and t.get("start") and first[0] > int(t["start"]) + 120:
                first = None
            t["buySource"] = "聪明钱交易纪录" if first else "GMGN"
            if not first:
                first = GMGN_FIRST_BUY(slug, address, t["ca"])
            if not first:
                raise Skip("GMGN 没有他买进这颗币的纪录")
            t["buyTs"], t["buyTx"] = first
            try:
                res = SCAN(chain, t["ca"], first[1], address, first[0])
            except NoHistory as exc:
                res = {"buyers": {}, "t": first[0], "txs": 0, "truncated": True, "coverage": 0, "provider": "", "noHistory": str(exc)}
            buyers = dict(res["buyers"])
            if res.get("truncated"):
                try:
                    top_rows = TOP_TRADERS(slug, t["ca"])
                    if res.get("noHistory") and not top_rows:
                        raise Skip(f"{res['noHistory']}；GMGN 前 {TOP_LIMIT} 名也没有数据")
                    extra = top_trader_buyers(chain, top_rows, address, int(res.get("t") or first[0]))
                    t["topAdded"] = sum(1 for a in extra if a not in buyers)
                    t["topChecked"] = TOP_LIMIT
                    for a, lead in extra.items():
                        buyers[a] = max(buyers.get(a, 0), lead)
                except Skip:
                    raise
                except Exception as exc:
                    if res.get("noHistory"):
                        raise Skip(f"{res['noHistory']}；GMGN 前 {TOP_LIMIT} 名也没拿到：{exc}") from exc
                    t["topError"] = f"GMGN 前 {TOP_LIMIT} 名没补到：{exc}"[:160]
            if res.get("noHistory"):
                t["noHistory"] = res["noHistory"]
            t.update(scanned=True, buyers=buyers, buyTs=res.get("t") or first[0], txs=res.get("txs"), truncated=bool(res.get("truncated")),
                     coverage=res.get("coverage"), provider=res.get("provider", ""), buyersBefore=len(buyers))
            if t.get("open") and t.get("buyTs"):
                t["elapsed"] = int(t["buyTs"]) - int(t["open"])
            if chain != "Solana":
                _job["txsParsed"] = _job.get("txsParsed", 0) + int(res.get("txs") or 0)
        except Skip as exc:
            t["skip"] = str(exc)[:200]
        except Exception as exc:
            if _stop.is_set():
                break
            t["skip"] = f"{type(exc).__name__}: {exc}"[:200]
        _job["tokensDone"] = _job.get("tokensDone", 0) + 1
    _job.update(phase="sum", note="统计谁在多颗赚钱的币都比他早买")
    agg = aggregate(tokens)
    cands = agg["candidates"][:SHOW_ROWS]
    _db(lambda conn: annotate(conn, chain, address, cands))
    result.update(agg, candidates=cands, totalCandidates=len(agg["candidates"]), stopped=_stop.is_set(),
                  tokens=[{k: v for k, v in t.items() if k != "buyers"} for t in tokens])
    if not cands:
        result["message"] = (f"扫了 {agg['scannedWins']} 颗赚钱的币，没有地址在 {MIN_HITS} 颗以上都比他早买"
                             if agg["scannedWins"] >= MIN_HITS else f"能扫的赚钱币不到 {MIN_HITS} 颗，比不出来")
    _finish(scan_id, "stopped" if _stop.is_set() else "done", result)


def _finish(scan_id: int, status: str, result: dict[str, Any]) -> None:
    result["finishedAt"] = int(time.time())
    _db(lambda conn: conn.execute("UPDATE upstream_scans SET finished_at=?, status=?, result=? WHERE id=?",
                                  (result["finishedAt"], status, json.dumps(result, ensure_ascii=False), scan_id)))


def start(payload: dict[str, Any], runner: Callable[[Callable[[], None]], None] | None = None) -> dict[str, Any]:
    chain = wl.lib_chain(payload.get("chain"))
    if chain not in CHAINS:
        raise ValueError("找上游只支持 BSC、Solana、Elysium、Robinhood（X Layer 要等 GMGN 官方工具开放持仓）")
    address = wl.norm(chain, payload.get("address"))
    if not wl.ADDRESS_RE[chain].match(address):
        raise ValueError(f"不是 {chain} 的钱包地址")
    with _lock:
        if _job.get("running"):
            raise RuntimeError(f"上一个找上游还在跑（{_job.get('address', '')}），等它跑完或按停止")
        _stop.clear()
        scan_id = _db(lambda conn: conn.execute("INSERT INTO upstream_scans(chain, address, started_at, status) VALUES (?,?,?,?)",
                                                (chain, address, int(time.time()), "running")).lastrowid)
        _job.clear()
        _job.update(running=True, id=scan_id, chain=chain, address=address, phase="start", startedAt=int(time.time()), finishedAt=None,
                    tokensTotal=0, tokensDone=0, txsParsed=0, note="", error="", current="")

    def run() -> None:
        try:
            _run(chain, address, scan_id)
        except Exception as exc:
            _job["error"] = f"{type(exc).__name__}: {exc}"[:300]
            try:
                _finish(scan_id, "error", {"chain": chain, "address": address, "rule": RULE, "error": _job["error"], "tokens": [], "candidates": []})
            except Exception:
                pass
        finally:
            _job.update(running=False, phase="done", finishedAt=int(time.time()))

    (runner or (lambda fn: threading.Thread(target=fn, name="upstream-scan", daemon=True).start()))(run)
    return {"ok": True, "id": scan_id, "job": dict(_job)}


def result(payload: dict[str, Any]) -> dict[str, Any]:
    def read(conn: Any) -> Any:
        if payload.get("id"):
            return conn.execute("SELECT * FROM upstream_scans WHERE id=?", (int(payload["id"]),)).fetchone()
        chain = wl.lib_chain(payload.get("chain"))
        address = wl.norm(chain, payload.get("address")) if chain else ""
        return conn.execute("SELECT * FROM upstream_scans WHERE chain=? AND address=? AND status!='running' ORDER BY id DESC LIMIT 1",
                            (chain, address)).fetchone()
    row = _db(read)
    if not row:
        return {"ok": True, "found": False}
    data = json.loads(row["result"] or "{}")
    if data.get("candidates"):
        _db(lambda conn: annotate(conn, row["chain"], row["address"], data["candidates"]))
        linked = _db(lambda conn: {r[0] for r in conn.execute("SELECT address FROM upstream_links WHERE target=?", (row["address"],))})
        for c in data["candidates"]:
            c["linked"] = c["address"] in linked
    shown = {x for c in data.get("candidates", []) for x in c.get("labels", [])} | {"upstream"}
    return {"ok": True, "found": True, "id": row["id"], "status": row["status"], "startedAt": row["started_at"],
            "finishedAt": row["finished_at"], "result": data,
            "labelRules": [{"id": r["id"], "label": r["label"], "group": r["group"]} for r in wl.RULES if r.get("group") and r["id"] in shown]}


def add(payload: dict[str, Any]) -> dict[str, Any]:
    scan_id = int(payload.get("id") or 0)
    want = {str(a).strip() for a in payload.get("addresses") or [] if str(a).strip()}
    if not scan_id or not want:
        raise ValueError("没有勾选地址")

    def work(conn: Any) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM upstream_scans WHERE id=?", (scan_id,)).fetchone()
        if not row:
            raise ValueError("找不到这次找上游的结果")
        data = json.loads(row["result"] or "{}")
        chain, target = row["chain"], row["address"]
        cands = {c["address"]: c for c in data.get("candidates") or []}
        now = int(time.time())
        added = created = 0
        for a in want:
            c = cands.get(a)
            if not c:
                continue
            if not wl._rows_for(conn, chain, a):
                created += wl._ensure_wallet(conn, chain, a, now)
            conn.execute("INSERT OR REPLACE INTO upstream_links(chain, address, target, scan_id, wins, losses, lead_median, added_at) VALUES (?,?,?,?,?,?,?,?)",
                         (chain, a, target, scan_id, c["wins"], c["losses"], c["leadMedian"], now))
            for r in wl._rows_for(conn, chain, a):
                wl.recompute_labels(conn, r["chain"], a, sibling=False)
            added += 1
        return {"added": added, "created": created}
    out = _db(work)
    return {"ok": True, **out}


def status(_payload: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"ok": True, "job": dict(_job)}


def stop(_payload: dict[str, Any] | None = None) -> dict[str, Any]:
    _stop.set()
    return {"ok": True, "job": dict(_job)}


def handle(path: str, payload: dict[str, Any]) -> dict[str, Any]:
    if path == "/api/upstream/start":
        return start(payload)
    if path == "/api/upstream/status":
        return status(payload)
    if path == "/api/upstream/stop":
        return stop(payload)
    if path == "/api/upstream/result":
        return result(payload)
    if path == "/api/upstream/add":
        return add(payload)
    raise ValueError("找不到此 API")
