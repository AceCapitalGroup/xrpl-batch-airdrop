#!/usr/bin/env python3
"""Offline safety tests. No network, no real keys, nothing is ever sent.

  python tests/test_offline.py

Each test builds the situation that could lose money or pay twice (a server that is behind, a
server that has dropped old ledgers, a lying fee, a damaged log, two copies running, bad input)
and checks that the tool refuses or waits instead of guessing.
"""
import csv
import io
import json
import os
import shutil
import sys
import tempfile
from contextlib import redirect_stdout
from decimal import Decimal

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from xrpl.wallet import Wallet

import build as B
import drop as D
import engine as E
import ledgerlib as L

TMP = tempfile.mkdtemp(prefix="airdrop-offline-")
SENDER = Wallet.create()
ISSUER = Wallet.create().classic_address
ADDRS = [Wallet.create().classic_address for _ in range(40)]
E.time.sleep = lambda s: None       # no real waiting in tests
L.time.sleep = lambda s: None


def dies(fn, *a, **k):
    """Run fn; return its exit message if it stopped with a plain error, else None."""
    try:
        with redirect_stdout(io.StringIO()):
            fn(*a, **k)
    except SystemExit as e:
        return str(e.code)
    return None


def base_cfg(**over):
    c = {"name": "t", "servers": ["https://example.invalid/"], "runs_dir": os.path.join(TMP, "runs"),
         "wallets": [{"label": "W1", "address": SENDER.classic_address}],
         "tokens": [{"name": "AAA", "currency": "AAA", "issuer": ISSUER, "amount": "1"}],
         "max_fee_drops": 10000, "batch_max_fee_drops": 3000}
    c.update(over)
    return c


def write_cfg(c, name="c.json"):
    p = os.path.join(TMP, name)
    json.dump(c, open(p, "w"))
    return p


def items(n):
    return [{"address": a, "amount": Decimal("1"), "currency": "AAA", "issuer": ISSUER, "name": "AAA"} for a in ADDRS[:n]]


class FakeLedger:
    """A ledger the test controls. `landed` maps tx id -> result code for what really applied.
    `visible` decides what account_tx shows; `proof` decides whether a missing tx is proven absent."""

    def __init__(self, base=10, open_fee=10):
        self.servers, self.clients, self.i = ["fake"], [None], 0
        self.base, self.open_fee = base, open_fee
        self.cur = 1000
        self.landed = {}
        self.reads = []         # scripted account_tx answers: each is (ids shown or None for all, upto)
        self.proof = True
        self.find_sees = True   # can a lookup by id see what landed?
        self.signed = []
        self.windows = []
        self.tk = list(range(5000, 5250))

    def next_server(self): pass
    def fees(self): return self.base, self.open_fee
    def reserves(self): return 1.0, 0.2
    def tickets(self, a): return list(self.tk)
    def validated_ledger(self): return {"seq": self.cur + 50}

    def account_info(self, a, li="validated"):
        return {"account_data": {"Balance": "900000000", "OwnerCount": 0, "Sequence": 7},
                "ledger_current_index": self.cur, "account_flags": {}}

    def request(self, req, allow_errors=(), client=None):
        name = type(req).__name__
        if name == "Ledger":
            return {"ledger_current_index": self.cur}
        if name == "AccountTx":
            show, upto = self.reads.pop(0) if self.reads else (None, self.cur + 50)
            if show == "error":
                raise RuntimeError("notSynced")
            txs = [{"validated": True, "hash": h, "ledger_index": self.cur + 1,
                    "meta": {"TransactionResult": res, "delivered_amount": self.delivered(h)}}
                   for h, res in self.landed.items() if show is None or h in show]
            return {"transactions": txs, "ledger_index_max": upto}
        raise AssertionError("unexpected request " + name)

    def delivered(self, h):
        return {"currency": "AAA", "issuer": ISSUER, "value": "1"}

    def find_tx(self, h, last_ledger, first_ledger=None):
        self.windows.append((first_ledger, last_ledger))
        if h in self.landed and self.find_sees:
            return {"validated": True, "result": self.landed[h], "delivered": self.delivered(h),
                    "ledger_index": self.cur + 1}, False
        return None, self.proof


def land(fake, how):
    """Make E._submit_all 'apply' each submitted Batch on the fake ledger. how(n, inner index) -> code or None."""
    count = {"n": 0}

    def submit(ledger, signed, start=0):
        fake.signed.append(signed)
        n = count["n"]
        count["n"] += 1
        if type(signed).__name__ != "Batch":
            code = how(n, 0)
            if code:
                fake.landed[signed.get_hash()] = code
            return "tesSUCCESS"
        codes = [how(n, i) for i in range(len(signed.raw_transactions))]
        if any(codes):
            fake.landed[signed.get_hash()] = "tesSUCCESS"
            for r, code in zip(signed.raw_transactions, codes):
                if code:
                    fake.landed[r.get_hash()] = code
        return "tesSUCCESS"
    E._submit_all = submit


def engine_cfg():
    return {"sender": SENDER.classic_address, "memo_text": "m", "max_fee_drops": 10000,
            "batch_max_fee_drops": 3000, "tag": "", "ticket_lls_ahead": 8}


def fresh_dir(name):
    d = os.path.join(TMP, name)
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    return d


def statuses(d):
    last = {}
    for r in L.read_log(d):
        last[r["tx_hash"]] = r["status"]
    return sorted(last.values())


def quiet(fn, *a, **k):
    with redirect_stdout(io.StringIO()):
        return fn(*a, **k)


# ------------------------------------------------------------------ tests

def test_normal_round():
    f = FakeLedger()
    land(f, lambda n, i: "tesSUCCESS")
    d = fresh_dir("normal")
    res, stop = quiet(E.ticket_wave, f, engine_cfg(), SENDER, d, [items(8), items(16)[8:]], f.tk)
    assert stop is None and [o for _, o, _ in res] == ["OK"] * 16
    assert statuses(d) == ["SUCCESS"] * 16


def test_lagging_read_is_not_a_miss():
    """Everything landed, but the server answering account_tx is behind and shows nothing. Before the
    fix this logged NOTAPPLIED and paid the whole round again."""
    f = FakeLedger()
    land(f, lambda n, i: "tesSUCCESS")
    f.reads = [(set(), f.cur + 50)] * 50      # every read is empty, though it claims to be past the last ledger
    d = fresh_dir("lag")
    res, stop = quiet(E.ticket_wave, f, engine_cfg(), SENDER, d, [items(8)], f.tk)
    assert [o for _, o, _ in res] == ["OK"] * 8 and stop is None, (res, stop)
    assert "NOTAPPLIED" not in statuses(d)


def test_error_read_is_not_a_miss():
    f = FakeLedger()
    land(f, lambda n, i: "tesSUCCESS")
    f.reads = [("error", 0)] * 3
    d = fresh_dir("err")
    res, stop = quiet(E.ticket_wave, f, engine_cfg(), SENDER, d, [items(8)], f.tk)
    assert [o for _, o, _ in res] == ["OK"] * 8


def test_no_proof_means_no_resend():
    """Nothing can be seen and no server can prove the payments are absent (history dropped, or the
    server is behind). They must stay PENDING: no NOTAPPLIED, no retry."""
    f = FakeLedger()
    land(f, lambda n, i: "tesSUCCESS")
    f.reads = [(set(), f.cur + 50)] * 200
    f.find_sees, f.proof = False, False
    d = fresh_dir("noproof")
    res, stop = quiet(E.ticket_wave, f, engine_cfg(), SENDER, d, [items(8)], f.tk)
    assert res == [] and stop and "could not be confirmed" in stop
    assert statuses(d) == ["PENDING"] * 8
    # and a full run stops there instead of sending again
    f2 = FakeLedger()
    land(f2, lambda n, i: "tesSUCCESS")
    f2.reads = [(set(), f2.cur + 50)] * 500
    f2.find_sees, f2.proof = False, False
    d2 = fresh_dir("noproof2")
    sent, skipped, left, stop = quiet(E.run_tickets, f2, engine_cfg(), SENDER, d2, items(16), 2)
    assert sent == 0 and stop and len(f2.signed) == 2, "exactly one round offered, never a second"


def test_proven_absent_is_retried():
    f = FakeLedger()
    land(f, lambda n, i: None)      # nothing lands
    d = fresh_dir("absent")
    res, stop = quiet(E.ticket_wave, f, engine_cfg(), SENDER, d, [items(8)], f.tk)
    assert [o for _, o, _ in res] == ["RETRY"] * 8 and stop is None
    assert statuses(d) == ["NOTAPPLIED"] * 8
    assert f.windows and all(w == (f.cur, f.cur + 8) for w in f.windows), "proof search is bounded by the signing ledger"
    assert all(r["ledger_index"] == str(f.cur) for r in L.read_log(d) if r["status"] == "PENDING")


def test_dead_rounds_stop():
    f = FakeLedger()
    land(f, lambda n, i: None)
    d = fresh_dir("dead")
    sent, skipped, left, stop = quiet(E.run_tickets, f, engine_cfg(), SENDER, d, items(16), 2)
    assert sent == 0 and len(left) == 16 and "rounds in a row" in stop
    assert len(f.signed) == 6, "three rounds of two Batches, then it stops"


def test_fee_cap_cannot_be_beaten():
    """A server reports an absurd base fee. Nothing may be signed above the cap."""
    for base, open_fee in ((500000000, 10), (10, 500000000)):
        f = FakeLedger(base, open_fee)
        land(f, lambda n, i: "tesSUCCESS")
        d = fresh_dir("fee")
        res, stop = quiet(E.ticket_wave, f, engine_cfg(), SENDER, d, [items(8)], f.tk)
        if base > 10:       # a base fee above the cap: nothing is signed at all
            assert res == [] and "fee" in stop and f.signed == [] and L.read_log(d) == []
        else:               # a busy network: the Batch is offered at the cap, never above it
            assert int(f.signed[0].fee) == 3000
        f.signed = []
        out = quiet(E.send_one, f, engine_cfg(), SENDER, d, items(1)[0])
        assert out[0] == "STOP" and f.signed == []
        assert quiet(E.release_tickets, f, engine_cfg(), SENDER) == (0, 250) and f.signed == []
    f = FakeLedger(10, 30)      # mildly busy: a Batch of 8 must pay 30 x 10, not 100
    land(f, lambda n, i: "tesSUCCESS")
    quiet(E.ticket_wave, f, engine_cfg(), SENDER, fresh_dir("fee2"), [items(8)], f.tk)
    assert int(f.signed[0].fee) == 300


def test_whole_round_failing_stops():
    """Every payment fails the same way (for example a token with a transfer fee). The run must stop,
    not mark the whole list 'failed' and report a clean finish."""
    f = FakeLedger()
    land(f, lambda n, i: "tecPATH_PARTIAL")
    d = fresh_dir("partial")
    sent, skipped, left, stop = quiet(E.run_tickets, f, engine_cfg(), SENDER, d, items(40), 2)
    assert stop and "tecPATH_PARTIAL" in stop and len(f.signed) == 2 and len(left) == 24


def test_one_bad_receiver_does_not_stop():
    f = FakeLedger()
    land(f, lambda n, i: "tecNO_LINE" if (n, i) == (0, 3) else "tesSUCCESS")
    d = fresh_dir("onebad")
    sent, skipped, left, stop = quiet(E.run_tickets, f, engine_cfg(), SENDER, d, items(16), 2)
    assert (sent, skipped, left, stop) == (15, 1, [], None)


def test_signed_payments_are_exact():
    f = FakeLedger()
    land(f, lambda n, i: "tesSUCCESS")
    quiet(E.ticket_wave, f, engine_cfg(), SENDER, fresh_dir("exact"), [items(8)], f.tk)
    b = f.signed[0].to_xrpl()
    assert b["TransactionType"] == "Batch" and len(b["RawTransactions"]) == 8
    for raw, it in zip(b["RawTransactions"], items(8)):
        t = raw["RawTransaction"]
        assert t["TransactionType"] == "Payment" and t["Destination"] == it["address"]
        assert t["Amount"] == {"currency": "AAA", "issuer": ISSUER, "value": "1"}
        assert "Paths" not in t and "SendMax" not in t and "DeliverMin" not in t
        assert t["Flags"] == 0x40000000, "inner-batch flag only: no partial payment"


def log_rows(d, rows):
    for r in rows:
        L.append_log(d, r)


def row(addr, h, status, result="", note=None):
    return {"address": addr, "amount": "1", "tx_hash": h, "last_ledger": 1008, "status": status, "result": result,
            "note": note if note is not None else "batch {} AAA/{}".format("0" * 64, ISSUER)}


H = ["%064X" % (i + 1) for i in range(20)]


def test_settle_never_guesses():
    key = "AAA/" + ISSUER
    d = fresh_dir("settle")
    log_rows(d, [row(ADDRS[0], H[0], "PENDING"), row(ADDRS[1], H[1], "PENDING"),
                 row(ADDRS[2], H[2], "PENDING"), row(ADDRS[2], H[2], "FAILED", "tecNO_LINE", "x"),
                 row(ADDRS[3], H[3], "PENDING"), row(ADDRS[3], H[3], "FAILED", "tecUNFUNDED_PAYMENT", "x"),
                 row(ADDRS[4], H[4], "PENDING"), row(ADDRS[4], H[4], "FAILED", "tecPATH_DRY", "x"),
                 row(ADDRS[5], H[5], "PENDING"), row(ADDRS[5], H[5], "NOTAPPLIED", "not applied", "x")])
    f = FakeLedger()
    f.landed = {H[0]: "tesSUCCESS"}
    f.proof = False                 # H[1]: not found, and no server can prove it is absent
    done, unknown = quiet(D.settle, f, d, "", write=True)
    assert unknown == 1
    assert (ADDRS[0], key) in done, "landed: paid"
    assert (ADDRS[1], key) in done, "unknown outcome must block a resend"
    assert (ADDRS[2], key) in done, "refused by the receiver: final"
    assert (ADDRS[3], key) not in done, "the sender ran out: must be tried again"
    assert (ADDRS[4], key) in done and (ADDRS[5], key) not in done
    done, _ = quiet(D.settle, f, d, "", write=False, retry_failed=True)
    assert (ADDRS[4], key) not in done, "--retry-failed reopens ambiguous failures"
    f.proof = True                  # now a server proves H[1] never applied: safe to send again
    done, unknown = quiet(D.settle, f, d, "", write=True)
    assert unknown == 0 and (ADDRS[1], key) not in done


def _led(answers):
    """A real Ledger object whose servers give the scripted answers to a tx lookup."""
    led = L.Ledger.__new__(L.Ledger)
    led.servers, led.i = ["s%d" % i for i in range(len(answers))], 0
    led.clients = list(range(len(answers)))
    led.request = lambda req, allow_errors=(), client=None: answers[client]
    return led


GONE = {"error": "txnNotFound", "searched_all": True}
MAYBE = {"error": "txnNotFound", "searched_all": False}


def _hit(result, ledger=1001):
    return {"validated": True, "ledger_index": ledger, "meta": {"TransactionResult": result, "delivered_amount": "1"}}


def test_wait_for_result_needs_proof():
    w = lambda *answers: L.wait_for_result(_led(list(answers)), H[0], 2000, timeout=0)[0]
    assert w(MAYBE, MAYBE) == "PENDING", "not found without proof is unknown"
    assert w(GONE, GONE) == "EXPIRED", "every server searched the full range: proof"
    assert w(GONE) == "EXPIRED", "a single configured server is trusted alone"
    assert w(MAYBE, GONE) == "PENDING", "one server claiming proof while another is unsure is NOT proof"
    assert w(GONE, MAYBE) == "PENDING"
    dead = _led([GONE, GONE])
    dead.request = lambda req, allow_errors=(), client=None: GONE if client == 0 else (_ for _ in ()).throw(RuntimeError("down"))
    assert L.wait_for_result(dead, H[0], 2000, timeout=0)[0] == "PENDING", "two servers configured: one answer is not enough"
    assert w(_hit("tesSUCCESS"), _hit("tesSUCCESS")) == "SUCCESS"
    assert w(_hit("tesSUCCESS"), MAYBE) == "SUCCESS", "a server that is merely behind does not block a result"
    assert w(_hit("tecNO_LINE"), _hit("tesSUCCESS")) == "PENDING", "servers disagree on the result: unknown"
    assert w(_hit("tecNO_LINE"), GONE) == "PENDING", "one says failed, one says absent: unknown"
    assert w(_hit(None), _hit(None)) == "PENDING", "validated without a result code settles nothing"
    assert w(_hit("garbage"), GONE) == "PENDING"
    seen = []
    led = _led([MAYBE])
    led.request = lambda req, allow_errors=(), client=None: seen.append((req.min_ledger, req.max_ledger)) or MAYBE
    L.wait_for_result(led, H[0], 2000, timeout=0)
    assert seen[0] == (2000 - L.TX_WINDOW, 2000), "the lookup must name the ledger range"
    L.wait_for_result(led, H[0], 2000, timeout=0, first_ledger=1992)
    assert seen[1] == (1991, 2000), "with the signing ledger known, only the ledgers it could be in are searched"
    L.wait_for_result(led, H[0], 2000, timeout=0, first_ledger=5)
    assert seen[2] == (2000 - L.TX_WINDOW, 2000), "a nonsense first ledger falls back to the wide window"


def test_empty_ledgers_proof_by_scan():
    """A server answers "searched_all: false" when the range holds an empty ledger. The tool then
    reads each ledger itself; only a full set of validated ledgers without the payment is proof."""
    def server(ledgers, searched=False):
        def request(req, allow_errors=(), client=None):
            if hasattr(req, "transaction"):
                return {"error": "txnNotFound", "searched_all": searched}
            seq = int(req.ledger_index)
            if seq not in ledgers:
                raise RuntimeError("ledger not found")
            validated, txs = ledgers[seq]
            return {"validated": validated, "ledger": {"ledger_index": seq, "transactions": txs}}
        led = _led([MAYBE])
        led.request = request
        return led
    full = {n: (True, [H[5]] if n % 2 else []) for n in range(1991, 2001)}
    w = lambda ledgers, **k: L.wait_for_result(server(ledgers), H[0], 2000, timeout=0, **k)[0]
    assert w(full, first_ledger=1992) == "EXPIRED", "every ledger read, payment in none: proof"
    assert w({**full, 1995: (False, [])}, first_ledger=1992) == "PENDING", "a ledger that is not validated proves nothing"
    assert w({k: v for k, v in full.items() if k != 1996}, first_ledger=1992) == "PENDING", "a missing ledger proves nothing"
    assert w({**full, 1997: (True, [H[0].lower()])}, first_ledger=1992) == "PENDING", "the payment is in a ledger: never 'absent'"
    assert w({**full, 1998: (True, [{"hash": H[0]}])}, first_ledger=1992) == "PENDING", "an answer in another shape proves nothing"
    assert w({**full, 1999: (True, None)}, first_ledger=1992) == "PENDING"
    wide = {n: (True, []) for n in range(1800, 2001)}
    assert w(wide) == "PENDING", "without the signing ledger the range is too wide to read ledger by ledger"
    assert L.SCAN_MAX <= 30


def test_result_without_code_is_not_final():
    """account_tx shows the payments as validated but with no result code. They must not be logged
    as failed (which a later run would reopen)."""
    f = FakeLedger()
    land(f, lambda n, i: "tesSUCCESS")
    real = f.request

    def request(req, allow_errors=(), client=None):
        r = real(req, allow_errors, client)
        for x in r.get("transactions", []):
            x["meta"] = {}
        return r
    f.request = request
    d = fresh_dir("nocode")
    res, stop = quiet(E.ticket_wave, f, engine_cfg(), SENDER, d, [items(8)], f.tk)
    assert [o for _, o, _ in res] == ["OK"] * 8, "settled by ID instead"
    d = fresh_dir("nocode2")
    log_rows(d, [row(ADDRS[0], H[0], "PENDING"), row(ADDRS[0], H[0], "FAILED", "None", "x")])
    f2 = FakeLedger()
    done, unknown = quiet(D.settle, f2, d, "", write=False)
    assert unknown == 1 and (ADDRS[0], "AAA/" + ISSUER) in done, "an old 'failed' row with no real code is never reopened"
    log_rows(d, [row(ADDRS[1], H[1], "PENDING"), row(ADDRS[1], H[1], "FAILED", "telBLACKLISTED", "x")])
    done, unknown = quiet(D.settle, f2, d, "", write=False)
    assert unknown == 1 and (ADDRS[1], "AAA/" + ISSUER) in done, "a receiver the servers refuse is final, not unknown"


def test_release_respects_fee_cap():
    f = FakeLedger(10, 1500)
    land(f, lambda n, i: "tesSUCCESS")
    c = dict(engine_cfg(), max_fee_drops=100)
    assert quiet(E.release_tickets, f, c, SENDER) == (0, 250) and f.signed == []


def test_second_folder_for_same_drop_refused():
    c, rd = make_run(name="2026-01-01_000000_t")
    c2, rd2 = make_run(name="2026-01-02_000000_t")
    L.start_log(os.path.join(rd, "W1"))
    msg = dies(D.run, c2, rd2, False)
    assert msg and "already sent payments" in msg, msg
    shutil.rmtree(rd); shutil.rmtree(rd2)
    # and the build-side guard works when the path has glob characters in it
    weird = os.path.join(TMP, "drops [2026]")
    os.makedirs(os.path.join(weird, "2026-01-01_000000_t", "W1"))
    L.start_log(os.path.join(weird, "2026-01-01_000000_t", "W1"))
    sys.argv = ["build.py", write_cfg(base_cfg(runs_dir=weird), "weird.json")]
    msg = dies(B.main)
    assert msg and "already sent payments" in msg, msg


def test_damaged_log_stops():
    d = fresh_dir("log0")
    open(L.log_path(d), "w").close()                    # zero-byte file left by a crash
    L.append_log(d, row(ADDRS[0], H[0], "SUCCESS", "tesSUCCESS"))
    assert L.read_log(d)[0]["status"] == "SUCCESS", "header is written when the file is empty"
    d = fresh_dir("log1")
    L.append_log(d, row(ADDRS[0], H[0], "PENDING"))
    with open(L.log_path(d), "a") as f:
        f.write("2026-01-01 00:00:00,rTORN")           # write cut off mid-line
    assert "middle of a line" in dies(L.read_log, d)
    d = fresh_dir("log2")
    with open(L.log_path(d), "w") as f:
        f.write("{},1,Success,,{},1,,,x\n".format(ADDRS[0], H[0]))
    assert dies(L.read_log, d), "no header: refuse"
    d = fresh_dir("log3")
    L.append_log(d, row(ADDRS[0], H[0], "PENDING"))
    with open(L.log_path(d), "a") as f:
        f.write("t,{},1,Success,,{},1,,,x\n".format(ADDRS[0], H[0]))
    assert "not a valid log row" in dies(L.read_log, d), "unknown status: refuse"
    if os.name == "posix":
        assert oct(os.stat(L.log_path(d)).st_mode & 0o777) == "0o600"


def make_run(cfg_over=None, rows=None, name="run"):
    cfg = base_cfg(**(cfg_over or {}))
    p = write_cfg(cfg, name + ".json")
    c = L.load_config(p)
    rd = fresh_dir(name)
    json.dump({"wallets": {w["label"]: w["address"] for w in c["wallets"]}}, open(os.path.join(rd, "build.json"), "w"))
    os.makedirs(os.path.join(rd, "W1"))
    with open(os.path.join(rd, "W1", "approved.csv"), "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["address", "amount", "note", "currency", "issuer"])
        w.writerows(rows if rows is not None else [[a, "1", "AAA", "AAA", ISSUER] for a in ADDRS[:3]])
    return c, rd


def test_list_is_checked():
    ok = [ADDRS[0], "1", "AAA", "AAA", ISSUER]
    for bad, why in (([ADDRS[1], "-5", "AAA", "AAA", ISSUER], "bad amount"),
                     ([ADDRS[1], "abc", "AAA", "AAA", ISSUER], "bad amount"),
                     ([ADDRS[1], "NaN", "AAA", "AAA", ISSUER], "bad amount"),
                     ([ADDRS[1], "1,5", "AAA", "AAA", ISSUER], "bad amount"),
                     (["rBAD", "1", "AAA", "AAA", ISSUER], "bad address"),
                     (["=cmd|x", "1", "AAA", "AAA", ISSUER], "bad address"),
                     ([ADDRS[0], "1", "AAA", "AAA", ISSUER], "listed twice"),
                     ([ADDRS[1], "1", "AAA", "ZZZ", ISSUER], "not in the config"),
                     ([ADDRS[1], "1"], "missing a column")):
        c, rd = make_run(rows=[ok, bad])
        msg = dies(D.load_items, c, rd)
        assert msg and why in msg, (bad, msg)
    c, rd = make_run(cfg_over={"never_pay": [ADDRS[0]]}, rows=[ok])
    assert "never-pay" in dies(D.load_items, c, rd)
    c, rd = make_run()
    assert len(quiet(D.load_items, c, rd)["W1"]) == 3
    json.dump({"wallets": {"W1": ADDRS[9]}}, open(os.path.join(rd, "build.json"), "w"))
    assert "not the ones this run was built for" in dies(D.load_items, c, rd)


def test_two_copies_cannot_run():
    import fcntl
    c, rd = make_run(name="lock")
    held = open(os.path.join(rd, ".lock"), "w")
    fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
    msg = dies(D.run, c, rd, True)
    assert msg and "another live run" in msg
    held.close()


def test_config_is_checked():
    other = Wallet.create().classic_address
    bad = [
        ({"servers": []}, "servers"), ({"servers": "https://x/"}, "servers"),
        ({"servers": ["http://example.com/"]}, "https://"), ({"servers": ["wss://x/"]}, "https://"),
        ({"wallets": []}, "wallets"), ({"wallets": [{"address": other}]}, "label"),
        ({"wallets": [{"label": "../../x", "address": other}]}, "label"),
        ({"wallets": [{"label": "/abs", "address": other}]}, "label"),
        ({"wallets": [{"label": "W1", "address": "rBAD"}]}, "not a valid XRPL address"),
        ({"wallets": [{"label": "W1", "address": other}, {"label": "w1", "address": ADDRS[0]}]}, "must not repeat"),
        ({"wallets": [{"label": "A", "address": other}, {"label": "B", "address": other}]}, "must not repeat"),
        ({"name": "../x"}, "name"), ({"runs_dir": ""}, "runs_dir"), ({"signer": "nope"}, "signer"),
        ({"tokens": []}, "tokens"),
        ({"tokens": [{"name": "A", "currency": "USDT", "issuer": ISSUER, "amount": "1"}]}, "currency code"),
        ({"tokens": [{"name": "A", "currency": "XRP", "issuer": ISSUER, "amount": "1"}]}, "currency code"),
        ({"tokens": [{"name": "A", "currency": "AAA", "issuer": "rBAD", "amount": "1"}]}, "issuer"),
        ({"tokens": [{"name": "A", "currency": "AAA", "issuer": SENDER.classic_address, "amount": "1"}]}, "sending wallets"),
        ({"tokens": [{"name": "A", "currency": "AAA", "issuer": ISSUER, "amount": "1"},
                     {"name": "B", "currency": "AAA", "issuer": ISSUER, "amount": "1"}]}, "listed once"),
        ({"never_pays": [ADDRS[0]]}, "does not know"),
        ({"tokens": [{"name": "A", "currency": "AAA", "issuer": ISSUER, "amount": "auto", "max_amout": "5"}]}, "unknown setting"),
        ({"never_pay": ADDRS[0]}, "never_pay"), ({"never_pay": ["rTYPO"]}, "never_pay"),
        ({"exclude_file": "missing.txt"}, "exclude_file"), ({"memo_text": 5}, "memo_text"),
        ({"memo_text": "x" * 600}, "memo_text"), ({"max_fee_drops": "x"}, "max_fee_drops"),
        ({"batch_max_fee_drops": 0}, "batch_max_fee_drops"), ({"batches_per_wallet": 28}, "batches_per_wallet"),
        ({"batches_per_wallet": "x"}, "batches_per_wallet"), ({"ticket_lls_ahead": 500}, "ticket_lls_ahead"),
    ]
    for amt in ("0", "-1", "abc", "", None, "NaN", "Infinity", "1e-20", "12345678901234567890", "1,5", "1,500"):
        bad.append(({"tokens": [{"name": "A", "currency": "AAA", "issuer": ISSUER, "amount": amt}]}, "amount"))
    for over, word in bad:
        msg = dies(L.load_config, write_cfg(base_cfg(**over)))
        assert msg and msg.startswith("ERROR:") and word in msg, (over, msg)
    assert "not found" in dies(L.load_config, os.path.join(TMP, "nope.json"))
    open(os.path.join(TMP, "broken.json"), "w").write("{not json")
    assert "not valid JSON" in dies(L.load_config, os.path.join(TMP, "broken.json"))
    c = L.load_config(write_cfg(base_cfg(signer="", tokens=[
        {"name": "Long", "currency": "4c4f4e474e414d45000000000000000000000000", "issuer": ISSUER, "amount": "auto"}])))
    assert c["signer"] == SENDER.classic_address and c["tokens"][0]["currency"].isupper()
    assert c["batches_per_wallet"] == 12 and os.path.isabs(c["runs_dir"])


def test_amounts():
    assert L.parse_amount("1,5") is None and L.parse_amount("1,500") is None, "a comma is never guessed"
    for bad in ("0", "-1", "1e5", "NaN", "Infinity", "", " ", "1.2.3", "12345678901234567890"):
        assert L.parse_amount(bad) is None, bad
    assert L.parse_amount("2.5") == Decimal("2.5") and L.parse_amount(".5") == Decimal("0.5")
    assert L.parse_amount("123456789012345") is not None
    assert L.fmt(Decimal("1E+3")) == "1000" and L.fmt(Decimal("0.000001200")) == "0.0000012"
    assert B.auto_amount(Decimal("1000"), 3) == Decimal("333.333")
    assert B.auto_amount(Decimal("1000"), 3) * 3 <= 1000 and B.auto_amount(Decimal("0"), 3) == 0


def test_own_list_file():
    cfg = L.load_config(write_cfg(base_cfg()))
    p = os.path.join(TMP, "list.csv")
    open(p, "w", encoding="utf-8-sig").write("address,amount,token\r\n{},2.5,AAA\r\n\r\n{},3,\r\n".format(ADDRS[0], ADDRS[1]))
    got = B.read_list(p, cfg)
    assert got == {("AAA", ADDRS[0]): Decimal("2.5"), ("AAA", ADDRS[1]): Decimal("3")}, "BOM and Windows line ends are fine"
    for body, word in (("address,amount\n{},\"2,5\"\n".format(ADDRS[0]), "no commas"),
                       ("address;amount\n{};1\n".format(ADDRS[0]), "first line names the columns"),
                       ("address,amount\n{},1,500\n".format(ADDRS[0]), "more fields"),
                       ("{},1\n".format(ADDRS[0]), "first line names the columns"),
                       ("address,amount\nrBAD,1\n", "not a valid XRPL address"),
                       ("address,amount,token\n{},1,NOPE\n".format(ADDRS[0]), "not a token name"),
                       ("address,amount\n{0},1\n{0},1\n".format(ADDRS[0]), "listed twice"),
                       ("address,amount\n", "no payment rows")):
        open(p, "w").write(body)
        msg = dies(B.read_list, p, cfg)
        assert msg and word in msg, (body, msg)
    assert "not found" in dies(B.read_list, os.path.join(TMP, "nolist.csv"), cfg)


def test_exclude_file():
    p = os.path.join(TMP, "ex.txt")
    open(p, "w", encoding="utf-8-sig").write("address\n\"{}\"\n{} # an exchange\n\n".format(ADDRS[0], ADDRS[1]))
    cfg = L.load_config(write_cfg(base_cfg(exclude_file=p, never_pay=[ADDRS[2]])))
    never = L.read_exclude(cfg)
    assert {ADDRS[0], ADDRS[1], ADDRS[2], SENDER.classic_address} <= never, "BOM, quotes and comments are handled"
    open(p, "w").write("{},{}\n".format(ADDRS[3], ADDRS[4]))
    assert "one address per line" in dies(L.read_exclude, cfg)
    open(p, "w").write("rTYPO\n")
    assert "not a valid XRPL address" in dies(L.read_exclude, cfg), "a typo is an error, never a silent skip"


def main():
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print("PASS  " + name)
        except Exception as e:
            failed += 1
            print("FAIL  {}: {}: {}".format(name, type(e).__name__, str(e)[:300]))
    shutil.rmtree(TMP, ignore_errors=True)
    print("\n{} of {} passed".format(len(tests) - failed, len(tests)))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
