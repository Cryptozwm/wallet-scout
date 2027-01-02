"""Core tests for Wallet Scout. Standard library only, no network.

Run from the project folder:  python -m unittest discover -s tests -v
"""
import importlib.util
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
TMP = tempfile.TemporaryDirectory()
os.environ["WALLET_SCOUT_DATA"] = str(Path(TMP.name) / "data")
os.environ["WALLET_SCOUT_CONFIG"] = str(Path(TMP.name) / "config.json")
# Partial override: only S and the strong-signal USD change, every other key keeps its default.
Path(os.environ["WALLET_SCOUT_CONFIG"]).write_text(json.dumps({"GRADE_FLOORS": {"S": 90}, "SIGNAL": {"strongUsd": 1500}}), encoding="utf-8")
sys.path.insert(0, str(ROOT))

import fomo_board as fb  # noqa: E402
import oss_config  # noqa: E402
import platform_match as pm  # noqa: E402
import smart_money as sm  # noqa: E402
import wallet_library as wl  # noqa: E402


def addr(n: int) -> str:
    return "0x" + format(n, "040x")


def stats(**pnl):
    base = {"realized_profit": 0, "realized_profit_pnl": 0, "buy": 0, "sell": 0, "bought_cost": 0, "last_timestamp": int(time.time()),
            "pnl_stat": {"token_num": 0, "winrate": 0, "pnl_2x_5x_num": 0, "pnl_gt_5x_num": 0, "pnl_lt_nd5_num": 0, "avg_holding_period": 0},
            "common": {"created_token_count": 0}}
    for k, v in pnl.items():
        if k in base["pnl_stat"]:
            base["pnl_stat"][k] = v
        elif k in base["common"]:
            base["common"][k] = v
        else:
            base[k] = v
    return base


class ConfigTest(unittest.TestCase):
    def test_partial_override_keeps_other_keys(self):
        self.assertEqual(sm.GRADE_FLOORS["S"], 90)
        self.assertIn("A", sm.GRADE_FLOORS)
        self.assertEqual(sm.SIGNAL["strongUsd"], 1500)
        self.assertIn("mediumUsd", sm.SIGNAL)

    def test_cfg_types(self):
        self.assertEqual(oss_config.cfg("NOT_SET", (1, 2)), (1, 2))
        self.assertEqual(oss_config.cfg("NOT_SET", {"a": 1}), {"a": 1})

    def test_example_config_matches_defaults(self):
        example = json.loads((ROOT / "config.example.json").read_text(encoding="utf-8"))
        for key in ("SCORE_WEIGHTS", "SCORE_SCALE", "SCORE_PENALTY", "GRADE_FLOORS", "GRADE_WEIGHT", "SIGNAL"):
            self.assertIn(key, example)
            self.assertIn(key, example["_help"])
        self.assertAlmostEqual(sum(example["SCORE_WEIGHTS"].values()), 1.0)


class XLayerTest(unittest.TestCase):
    def test_chain_is_supported(self):
        self.assertIn("xlayer", sm.CHAINS)
        self.assertNotIn("robinhood", sm.CHAINS)
        self.assertTrue(sm.fits_chain("xlayer", addr(1)))
        self.assertEqual(sm.LIB_CHAIN["xlayer"], "X Layer")

    def test_stables_and_wrapped_stocks_are_not_memes(self):
        self.assertTrue(sm.non_meme("xlayer", "0x1e4a5963abfd975d8c9021ce480b42188849d41d", "USDT"))
        self.assertTrue(sm.non_meme("xlayer", addr(2), "wNVDAx"))
        self.assertFalse(sm.non_meme("xlayer", addr(3), "wojak"))

    def test_retired_chain_keeps_its_data(self):
        def work(conn):
            conn.execute("DELETE FROM sm_wallets")
            conn.execute("INSERT INTO sm_wallets (chain, address, watch) VALUES ('robinhood', ?, 1)", (addr(4),))
            conn.execute("INSERT INTO sm_trades (chain, tx, maker, token, side, symbol, usd, amount, price, ts, source) "
                         "VALUES ('robinhood', 'rt', ?, ?, 'buy', 'T', 100, 1, 1, ?, 'test')", (addr(4), addr(5), int(time.time())))
            sm._retire_robinhood(conn)
            one = lambda sql: conn.execute(sql).fetchone()[0]  # noqa: E731
            return (one("SELECT COUNT(*) FROM sm_wallets WHERE chain='robinhood'"), one("SELECT COUNT(*) FROM sm_wallets_retired WHERE chain='robinhood'"),
                    one("SELECT COUNT(*) FROM sm_trades WHERE chain='robinhood'"), one("SELECT COUNT(*) FROM sm_trades_archive WHERE chain='robinhood'"))
        self.assertEqual(sm.db(work), (0, 1, 0, 1))


class XLayerPlatformTest(unittest.TestCase):
    CA = addr(0xCA)

    def test_pump_hot_reads_the_xlayer_board(self):
        board = {"serverTs": time.time() * 1000, "entries": [{"m": self.CA, "t": "CAT", "ath": 400000, "age": 60}, {"m": "So11111111111111111111111111111111111111112", "t": "SOL"}]}
        with mock.patch.object(sm, "_pump_hot_direct", return_value=board) as direct:
            tokens = sm.pump_hot("xlayer")
        direct.assert_called_once_with("xlayer")
        self.assertEqual([t["ca"] for t in tokens], [self.CA])
        self.assertEqual(sm.PUMP_HOT_CAIP["xlayer"], "eip155:196")

    def test_mining_queue(self):
        self.assertEqual([j[0] for j in sm.mine_jobs("xlayer", "pump", None)], ["xlayer", "bsc", "sol"])
        self.assertEqual(sm.mine_jobs("bsc", "fomo", [{"chain": "xlayer", "ca": self.CA, "symbol": "CAT"}]), [("xlayer", [self.CA], {self.CA: "CAT"})])

    def test_fomo_board_keeps_xlayer_holdings(self):
        people = fb.parse_board({"kind": "fomo-board", "users": [{"h": "alice", "hold": [[self.CA, 196, 1234.5]], "ranks": {"24h": 1}}]})
        self.assertEqual(people[0]["evm"][0][0], "xlayer")

    def test_names_match_by_amount(self):
        holders = [{"address": addr(0xB00 + i), "amount_cur": 9000.25 - i * 1000} for i in range(5)]
        now = time.time() * 1000
        with mock.patch.object(pm, "gmgn_holders", return_value=holders):
            out = pm.match({"ca": self.CA, "chain": "xlayer",
                            "fomoList": {"ca": self.CA, "networkId": 196, "at": now, "total": 1, "holders": [{"handle": "alice", "amount": 9000.25}]},
                            "pumpList": {"ca": self.CA, "at": now, "positions": [{"userName": "bob", "amountHeld": 8000.25, "walletAddress": "x"}]}})
        rows = {r["address"]: r for r in out["rows"]}
        self.assertEqual(rows[addr(0xB00)]["fomoHandle"], "alice")
        self.assertEqual(rows[addr(0xB01)]["pumpName"], "bob")

    def test_wallet_type_asks_xlayer_in_small_batches(self):
        fomo, old, plain = addr(0xF0), addr(0xF1), [addr(0xE00 + i) for i in range(22)]
        sizes = []

        def codes(addresses, rpcs, name):
            if name == "X Layer":
                sizes.append(len(addresses))
            return {a: "fomo" if a == fomo and name == "X Layer" else "eoa" for a in addresses}

        sm.db(lambda conn: conn.execute("INSERT OR REPLACE INTO sm_evm_kind (address, kind, delegate, checked_at) VALUES (?, 'fomo', '', 0)", (old,)))
        with mock.patch.object(sm, "chain_codes", side_effect=codes), mock.patch.object(sm, "evm_code_kind", side_effect=lambda code: (code, "")):
            kinds = sm.evm_kinds([fomo, old, *plain])
        self.assertEqual((kinds[fomo], kinds[old], kinds[plain[0]]), ("fomo", "fomo", "eoa"))
        self.assertEqual(sum(sizes), 24)
        self.assertLessEqual(max(sizes), 10)


class ScoreTest(unittest.TestCase):
    def test_grades_follow_floors(self):
        self.assertEqual(sm.grade_of(95), "S")
        self.assertEqual(sm.grade_of(85), "A")
        self.assertEqual(sm.grade_of(sm.GRADE_FLOORS["B"]), "B")
        self.assertEqual(sm.grade_of(0), "D")

    def test_strong_wallet_scores_high(self):
        s = sm.SCORE_SCALE
        out = sm.compute_score(stats(realized_profit=s["profitFullUsd"], realized_profit_pnl=s["roiFull"], buy=200, sell=150,
                                     bought_cost=200 * 500, token_num=s["sampleFull"], winrate=s["winFull"],
                                     pnl_2x_5x_num=s["sampleFull"]))
        self.assertGreaterEqual(out["score"], 95)
        self.assertEqual(out["stats"]["penalties"], [])

    def test_empty_wallet_scores_low(self):
        out = sm.compute_score(stats())
        self.assertLessEqual(out["score"], 5)
        self.assertEqual(out["grade"], "D")
        self.assertIn("thin", out["stats"]["penalties"])

    def test_penalties(self):
        out = sm.compute_score(stats(realized_profit=5000, realized_profit_pnl=0.3, buy=40, sell=40, bought_cost=40 * 5,
                                     token_num=10, winrate=0.5, created_token_count=8))
        self.assertIn("dev", out["stats"]["penalties"])
        self.assertIn("dust", out["stats"]["penalties"])
        self.assertIn("发币方", out["style"])

    def test_rule_texts_use_config(self):
        texts = " ".join(r["rule"] for r in sm.SCORE_RULES)
        self.assertIn(f"{sm.SCORE_SCALE['sampleFull']} 颗满分", texts)
        self.assertIn(f"S {sm.GRADE_FLOORS['S']} 分以上", sm.GRADE_TEXT)


class SignalTest(unittest.TestCase):
    token = addr(0xA1)

    def setUp(self):
        def reset(conn):
            for table in ("sm_trades", "sm_wallets", "sm_tokens"):
                conn.execute(f"DELETE FROM {table}")
            conn.execute("INSERT INTO sm_tokens (chain, ca, symbol, launchpad, supply, mcap) VALUES ('bsc', ?, 'TEST', 'fourmeme', 1e9, 50000)",
                         (self.token,))
        sm.db(reset)

    def add(self, n: int, grade: str, buy: float, sell: float = 0.0):
        now = int(time.time())

        def work(conn):
            a = addr(n)
            conn.execute("INSERT INTO sm_wallets (chain, address, grade, score, watch) VALUES ('bsc', ?, ?, 70, 1)", (a, grade))
            conn.execute("INSERT INTO sm_trades (chain, tx, maker, token, side, symbol, usd, amount, price, ts, source) "
                         "VALUES ('bsc', ?, ?, ?, 'buy', 'TEST', ?, 1, 0.00005, ?, 'test')", (f"b{n}", a, self.token, buy, now - 600))
            if sell:
                conn.execute("INSERT INTO sm_trades (chain, tx, maker, token, side, symbol, usd, amount, price, ts, source) "
                             "VALUES ('bsc', ?, ?, ?, 'sell', 'TEST', ?, 1, 0.00005, ?, 'test')", (f"s{n}", a, self.token, sell, now - 300))
        sm.db(work)

    def strength(self):
        out = sm.overview({"chain": "bsc", "window": 3600, "minUsd": 50}, None)
        found = [s for s in out["signals"] if s["ca"] == self.token]
        return found[0]["strength"] if found else None

    def test_strong(self):
        per = sm.SIGNAL["strongUsd"] / sm.SIGNAL["strongWallets"] + 1
        for i in range(sm.SIGNAL["strongWallets"]):
            self.add(i + 1, "A", per)
        self.assertEqual(self.strength(), "strong")

    def test_medium(self):
        per = sm.SIGNAL["mediumUsd"] / sm.SIGNAL["mediumWallets"] + 1
        for i in range(sm.SIGNAL["mediumWallets"]):
            self.add(i + 1, "B", per)
        self.assertEqual(self.strength(), "medium")

    def test_exited_wallets_do_not_count(self):
        per = sm.SIGNAL["mediumUsd"]
        self.add(1, "A", per)
        self.add(2, "A", per, sell=per)
        self.assertNotEqual(self.strength(), "medium")

    def test_low_weight_wallets_do_not_count(self):
        for i in range(4):
            self.add(i + 1, "D", 1000)
        self.assertIsNone(self.strength())

    def pool(self, market, gmgn):
        """Set the pool size seen by the market site and the size confirmed by GMGN (None = not checked)."""
        now = int(time.time())
        sm.db(lambda conn: conn.execute("UPDATE sm_tokens SET liquidity=?, pool_usd=?, pool_at=? WHERE ca=?",
                                        (market, gmgn, now if gmgn is not None else None, self.token)))
        return sm.overview({"chain": "bsc", "window": 3600, "minUsd": 50}, None)["signals"][0]

    def test_empty_pool_needs_both_sources(self):
        for i in range(sm.SIGNAL["strongWallets"]):
            self.add(i + 1, "A", sm.SIGNAL["strongUsd"])
        for market, gmgn, strength, shown, warned in ((9000, None, "strong", 9000, False), (2, None, "strong", None, False),
                                                      (2, 8000, "strong", 8000, False), (2, 12, "medium", 12, True)):
            s = self.pool(market, gmgn)
            self.assertEqual((s["strength"], s["liquidity"], any(f["level"] == "danger" for f in s["flags"])), (strength, shown, warned))

    def test_limit_keeps_total(self):
        per = sm.SIGNAL["mediumUsd"]
        self.add(1, "A", per)
        self.add(2, "A", per)

        def more(conn):
            for i in range(3):
                conn.execute("INSERT INTO sm_tokens (chain, ca, symbol, launchpad, supply, mcap) VALUES ('bsc', ?, 'T', 'fourmeme', 1e9, 50000)", (addr(0xB0 + i),))
                conn.execute("INSERT INTO sm_trades (chain, tx, maker, token, side, symbol, usd, amount, price, ts, source) "
                             "SELECT chain, tx || ?, maker, ?, side, symbol, usd, amount, price, ts, source FROM sm_trades WHERE token=?",
                             (str(i), addr(0xB0 + i), self.token))
        sm.db(more)
        out = sm.overview({"chain": "bsc", "window": 3600, "minUsd": 50, "limit": 1}, None)
        self.assertEqual((len(out["signals"]), out["total"]), (1, 4))

    def test_each_chain_has_its_own_price_slots(self):
        now = int(time.time())

        def fill(conn):
            for chain, count in (("bsc", 10), ("xlayer", 300)):
                for i in range(count):
                    conn.execute("INSERT INTO sm_trades (chain, tx, maker, token, side, usd, amount, price, ts) VALUES (?, ?, ?, ?, 'buy', 100, 1, 1, ?)",
                                 (chain, f"p{i}", addr(9), addr(0x1000 + i), now - i))
        sm.db(fill)
        with mock.patch.dict(sm._signal_seen, clear=True):
            sm.note_signals([{"chain": "xlayer", "ca": addr(0x1000 + 299)}])
            hot = sm.db(lambda conn: sm.hot_tokens(conn, now - 3600))
        self.assertEqual((len(hot["bsc"]), len(hot["xlayer"])), (10, sm.PRICE_SLOTS["xlayer"]))
        self.assertEqual(hot["xlayer"][0], addr(0x1000 + 299))

    def test_prune_in_batches_moves_everything(self):
        now = int(time.time())

        def fill(conn):
            conn.execute("DELETE FROM sm_trades_archive")
            for i in range(25):
                conn.execute("INSERT INTO sm_trades (chain, tx, maker, token, side, usd, amount, price, ts) VALUES ('bsc', ?, ?, ?, 'buy', 100, 1, 1, ?)",
                             (f"o{i}", addr(9), self.token, now - sm.KEEP_SECONDS - 60 - i if i < 20 else now))
        sm.db(fill)
        with mock.patch.object(sm, "PRUNE_BATCH", 7):
            sm.prune()
        count = lambda table: sm.db(lambda conn: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])  # noqa: E731
        self.assertEqual((count("sm_trades"), count("sm_trades_archive")), (5, 20))

    def test_reads_do_not_wait_for_the_write_lock(self):
        with wl.LOCK:
            self.assertEqual(sm.db_read(lambda conn: conn.execute("SELECT COUNT(*) FROM sm_tokens").fetchone()[0]), 1)


class GeckoTerminalTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("wallet_server", ROOT / "wallet-server.py")
        cls.ws = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.ws)

    def ask(self, *replies):
        self.ws._gecko_cache.clear()
        with mock.patch.object(self.ws, "request_json", side_effect=list(replies)) as req, mock.patch.object(self.ws.time, "sleep"):
            try:
                return self.ws.dexscreener_pairs("X Layer", addr(7)), req.call_count
            except RuntimeError as exc:
                return str(exc), req.call_count

    def test_rate_limit_is_retried(self):
        limited = RuntimeError("HTTP 429")
        out, calls = self.ask(limited, limited, {"data": []})
        self.assertEqual((out["pairs"], calls), ([], 3))

    def test_rate_limit_is_not_reported_as_no_pool(self):
        out, calls = self.ask(*[RuntimeError("HTTP 429")] * 4)
        self.assertIn("限流", out)
        self.assertEqual(calls, 4)


if __name__ == "__main__":
    unittest.main()
