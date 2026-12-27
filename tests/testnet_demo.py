#!/usr/bin/env python3
"""End-to-end run on the XRPL TESTNET. No real funds, no secrets of yours.

  python tests/testnet_demo.py            # 60 receiving wallets
  python tests/testnet_demo.py 200        # more

It asks the testnet faucet for an issuer, three sending wallets and two funding wallets, makes a
token, opens trust lines on fresh receiving wallets, builds the drop, sends it with all three
wallets signed by one key, checks every balance on the ledger, then runs the same drop again to
show that nobody is paid twice. Every key here is a throwaway testnet key that lives in memory only.
"""
import json
import os
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from xrpl.clients import JsonRpcClient
from xrpl.models.amounts import IssuedCurrencyAmount as IA
from xrpl.models.requests import AccountInfo, AccountLines
from xrpl.models.transactions import AccountSet, Payment, SetRegularKey, TrustSet
from xrpl.transaction import autofill, sign, submit, submit_and_wait
from xrpl.wallet import Wallet, generate_faucet_wallet

import drop

NET = "https://s.altnet.rippletest.net:51234"
WORK = os.path.join(HERE, ".work")


def many(jobs, n=8):
    """Submit (transaction, wallet) pairs on n threads; each must succeed."""
    errors = []

    def worker(chunk):
        c = JsonRpcClient(NET)
        for tx, w in chunk:
            for attempt in range(4):
                try:
                    r = submit_and_wait(tx, c, w)
                    assert r.result["meta"]["TransactionResult"] == "tesSUCCESS", r.result["meta"]["TransactionResult"]
                    break
                except Exception as e:
                    if attempt == 3:
                        errors.append(str(e)[:100])
                    time.sleep(2)
    threads = [threading.Thread(target=worker, args=(jobs[i::n],)) for i in range(n)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    if errors:
        sys.exit("setup failed: {}".format(errors[:3]))


def main():
    n_rec = int(sys.argv[1]) if len(sys.argv) > 1 else 60
    c = JsonRpcClient(NET)
    os.makedirs(WORK, exist_ok=True)
    print("Asking the testnet faucet for wallets...", flush=True)
    issuer = generate_faucet_wallet(c)
    submit_and_wait(AccountSet(account=issuer.classic_address, set_flag=8), c, issuer)   # default ripple
    senders = [generate_faucet_wallet(c) for _ in range(3)]
    funders = [generate_faucet_wallet(c) for _ in range(2)]
    for s in senders[1:]:       # the first sender's key signs for the other two
        submit_and_wait(SetRegularKey(account=s.classic_address, regular_key=senders[0].classic_address), c, s)
    many([(TrustSet(account=s.classic_address, limit_amount=IA(currency=cur, issuer=issuer.classic_address, value="1000000")), s)
          for s in senders for cur in ("AAA", "BBB")], 3)
    for s in senders:
        for cur in ("AAA", "BBB"):
            submit_and_wait(Payment(account=issuer.classic_address, destination=s.classic_address,
                                    amount=IA(currency=cur, issuer=issuer.classic_address, value="1000")), c, issuer)
    print("Senders ready. Funding {} receiving wallets...".format(n_rec), flush=True)
    rec = [Wallet.create() for _ in range(n_rec)]
    for fi, f in enumerate(funders):
        seq = c.request(AccountInfo(account=f.classic_address, ledger_index="current")).result["account_data"]["Sequence"]
        for j, r in enumerate(rec[fi::2]):
            submit(sign(autofill(Payment(account=f.classic_address, destination=r.classic_address,
                                         amount="1500000", sequence=seq + j), c), f), c)
            if j % 8 == 7:
                time.sleep(4)
    time.sleep(12)
    # Every receiver trusts AAA; three in five also trust BBB. The last receiver's AAA line is full
    # (limit 0.5 for a payment of 1), so the build must leave it out.
    jobs = []
    for i, r in enumerate(rec):
        jobs.append((TrustSet(account=r.classic_address, limit_amount=IA(
            currency="AAA", issuer=issuer.classic_address, value="0.5" if i == n_rec - 1 else "1000")), r))
        if i < n_rec * 3 // 5:
            jobs.append((TrustSet(account=r.classic_address, limit_amount=IA(currency="BBB", issuer=issuer.classic_address, value="1000")), r))
    many(jobs, 10)

    cfg = {"name": "demo", "servers": [NET], "runs_dir": os.path.join(WORK, "runs"),
           "signer": senders[0].classic_address,
           "wallets": [{"label": "W{}".format(i + 1), "address": s.classic_address} for i, s in enumerate(senders)],
           "tokens": [{"name": "AAA", "currency": "AAA", "issuer": issuer.classic_address, "amount": "1"},
                      {"name": "BBB", "currency": "BBB", "issuer": issuer.classic_address, "amount": "auto"}],
           "never_pay": [], "memo_text": "testnet demo", "max_fee_drops": 10000, "batch_max_fee_drops": 3000,
           "batches_per_wallet": 2}
    cfg_path = os.path.join(WORK, "config.json")
    json.dump(cfg, open(cfg_path, "w"), indent=1)

    print("\n--- build", flush=True)
    b = subprocess.run([sys.executable, os.path.join(ROOT, "build.py"), cfg_path], capture_output=True, text=True)
    print(b.stdout + b.stderr)
    run_dir = [l.split(": ", 1)[1] for l in b.stdout.splitlines() if l.startswith("List written")][0]

    print("--- drop (live, on testnet)", flush=True)
    cfg = __import__('ledgerlib').load_config(cfg_path)
    res = drop.run(cfg, run_dir, True, wallet=senders[0], confirm=lambda: "SEND")
    sent = sum(r[0] for r in res.values())

    print("\n--- check every receiving wallet on the ledger", flush=True)
    time.sleep(5)
    want_aaa, want_bbb = n_rec - 1, n_rec * 3 // 5
    got = {"AAA": 0, "BBB": 0}
    wrong = 0
    for r in rec:
        for l in c.request(AccountLines(account=r.classic_address, ledger_index="validated")).result["lines"]:
            if float(l["balance"]) > 0:
                got[l["currency"]] += 1
            if l["currency"] == "AAA" and l["balance"] not in ("1", "0"):
                wrong += 1
    held = [len(c.request(__import__("xrpl").models.requests.AccountObjects(account=s.classic_address, type="ticket")).result["account_objects"])
            for s in senders]
    print("AAA paid to {} (want {}), BBB paid to {} (want {}), wrong amounts {}, Tickets left on senders {}".format(
        got["AAA"], want_aaa, got["BBB"], want_bbb, wrong, held))

    print("\n--- run the same drop again: nobody may be paid twice", flush=True)
    res2 = drop.run(cfg, run_dir, True, wallet=senders[0], confirm=lambda: "SEND")
    ok = (got["AAA"] == want_aaa and got["BBB"] == want_bbb and wrong == 0 and sent == want_aaa + want_bbb
          and res2 == {} and held == [0, 0, 0])
    print("\nRESULT: {}".format("PASS" if ok else "FAIL"))
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
