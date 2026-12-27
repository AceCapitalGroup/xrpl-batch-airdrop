#!/usr/bin/env python3
"""Get a sending wallet ready: trust lines for the tokens it will send, and (for helper wallets) a
regular key so one secret can sign for every sending wallet.

  python setup_wallet.py config.json rWALLET                 # dry run: shows what is missing
  python setup_wallet.py config.json rWALLET --live          # asks for rWALLET's OWN secret
  python setup_wallet.py config.json rWALLET --remove-key --live   # after the drop: take the regular key off again

Run it once for every sending wallet, the signer wallet included (for the signer it only adds trust
lines).

READ THIS: setting the signer as a helper wallet's regular key gives the signer's key FULL control of
that helper wallet. It can spend everything in it. Only use a config you wrote yourself, with a
signer wallet you own, and remove the key when the drop is finished (--remove-key) or use helper
wallets made only for drops.

No payment is made. Safe to run again: it only does what is still missing.
"""
import argparse
import sys
import time

import keys as K
import ledgerlib as L

LIMIT = "10000000000"   # trust line limit for a sending wallet: roomy, so it can always hold what it sends
MAX_FEE = 2000          # most it pays per setting, in drops; above this it waits


def main():
    ap = argparse.ArgumentParser(description="Prepare a sending wallet (dry run unless --live)")
    ap.add_argument("config")
    ap.add_argument("account")
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--replace-key", action="store_true", help="replace a different regular key the wallet already has")
    ap.add_argument("--remove-key", action="store_true", help="remove the wallet's regular key and do nothing else")
    a = ap.parse_args()
    cfg = L.load_config(a.config, need_tokens=not a.remove_key)
    signer = cfg["signer"]
    if a.account not in [w["address"] for w in cfg["wallets"]]:
        L.die("{} is not one of the sending wallets in this config.".format(L.clean(a.account, 40)))
    try:
        run(a, cfg, signer)
    except (RuntimeError, OSError) as e:
        L.die(L.clean(e, 300))


def run(a, cfg, signer):
    ledger = L.Ledger(cfg["servers"])
    info = ledger.account_info(a.account)
    if info is None:
        L.die("{} is not on the ledger. Fund it with XRP first.".format(a.account))
    ad = info["account_data"]
    master_off = bool(info.get("account_flags", {}).get("disableMasterKey"))
    cur_key = ad.get("RegularKey")

    if a.remove_key:
        todo, need_key = [], False
        if not cur_key:
            print("\n{} has no regular key. Nothing to do.".format(a.account))
            return
        if master_off:
            L.die("the master key of this wallet is disabled. Removing its regular key would lock it for good. Nothing sent.")
    else:
        have = {(l["currency"], l["account"]) for l in ledger.lines(a.account)}
        todo = [t for t in cfg["tokens"] if (t["currency"], t["issuer"]) not in have]
        need_key = a.account != signer and cur_key != signer
        if need_key:
            if ledger.account_info(signer) is None:
                L.die("the signer wallet {} is not on the ledger.".format(signer))
            if master_off:
                L.die("the master key of this wallet is disabled, so its regular key is its only key. This tool "
                      "will not change it. Nothing sent.")
            if cur_key and not a.replace_key:
                L.die("this wallet already has a different regular key ({}). Replacing it removes that key's access. "
                      "Add --replace-key if that is what you want. Nothing sent.".format(cur_key))

    base_r, inc_r = ledger.reserves()
    bal = int(ad["Balance"]) / 1e6
    reserve_after = base_r + inc_r * (int(ad["OwnerCount"]) + len(todo))
    print("\nWallet : {}".format(a.account))
    print("XRP    : {:.6f}   reserved after setup {:.1f}   free after {:.2f}".format(bal, reserve_after, bal - reserve_after))
    if a.remove_key:
        print("Regular key: {}  ->  (none)".format(cur_key))
    else:
        print("Lines  : {} to add".format(len(todo)))
        for t in todo:
            print("    + {:<12} {}".format(t["name"], t["issuer"]))
        if a.account != signer:
            print("Regular key: {}  ->  {}".format(cur_key or "(none)", signer if need_key else "no change"))
    if need_key:
        print("\n  !! This gives the key of {} FULL control of this wallet.".format(signer))
        print("  !! It will be able to spend everything in it. Its own key keeps working too.")
        print("  !! Remove it after the drop with:  python setup_wallet.py <config> {} --remove-key --live".format(a.account))
    steps = len(todo) + int(need_key) + int(a.remove_key)
    if steps == 0:
        print("\nEverything is already set. Nothing to do.")
        return
    if bal - reserve_after < 0.5:
        L.die("not enough XRP: {:.1f} would be reserved, plus a little for fees. Nothing sent.".format(reserve_after))
    if not a.live:
        print("\nDRY RUN: nothing was sent. {} setting(s) would be signed. Add --live to sign.".format(steps))
        return

    print("\nThis signs {} setting(s) on {}. No payment is made.".format(steps, a.account))
    wallet = K.load_wallet(a.account, cur_key, master_off)
    if need_key:
        if input("To hand control to the signer, type the LAST 6 characters of the signer address: ").strip() != signer[-6:]:
            sys.exit("That does not match. Nothing sent.")
    if input("Type SET to confirm: ").strip() != "SET":
        sys.exit("Cancelled. Nothing sent.")

    from xrpl.models.amounts import IssuedCurrencyAmount
    from xrpl.models.transactions import SetRegularKey, TrustSet, TrustSetFlag
    from xrpl.transaction import sign, submit

    txs = [("Line " + t["name"], TrustSet(
        account=a.account, flags=TrustSetFlag.TF_SET_NO_RIPPLE, sequence=0, fee="0",
        limit_amount=IssuedCurrencyAmount(currency=t["currency"], issuer=t["issuer"], value=LIMIT))) for t in todo]
    if need_key:    # last, so every earlier step is signed by the wallet's own key
        txs.append(("Regular key", SetRegularKey(account=a.account, regular_key=signer, sequence=0, fee="0")))
    if a.remove_key:
        txs.append(("Remove regular key", SetRegularKey(account=a.account, sequence=0, fee="0")))

    ok = 0
    for label, tx in txs:
        status, f, h = "PENDING", {}, ""
        for _ in range(6):      # a step proven not to have applied is signed again; an unknown one is not
            fee = None
            for attempt in range(60):
                base, open_fee = ledger.fees()
                fee = max(base, open_fee, 10)
                if fee <= min(MAX_FEE, cfg["max_fee_drops"]):
                    break
                if attempt % 5 == 0:
                    print("    network busy (fee {} drops); waiting".format(fee))
                time.sleep(6)
            else:
                break
            inf = ledger.account_info(a.account, "current")
            lls = int(inf["ledger_current_index"]) + 15
            t = type(tx).from_dict(dict(tx.to_dict(), sequence=int(inf["account_data"]["Sequence"]), fee=str(fee),
                                        last_ledger_sequence=lls))
            signed = sign(t, wallet)
            h = signed.get_hash()
            for c in ledger.clients:    # offer it to every server: one can refuse what the others take
                try:
                    submit(signed, c)
                except Exception:
                    pass
            status, f = L.wait_for_result(ledger, h, lls, timeout=150)
            if status != "EXPIRED":
                break
            print("    {} did not land; trying again".format(label))
        print("  {:<20} {}  {}".format(label, {"FAILED": "FAILED " + str(f.get("result")), "PENDING": "NOT CONFIRMED",
                                             "EXPIRED": "DID NOT LAND"}.get(status, status), h))
        if status != "SUCCESS":
            print("STOPPED at that step. Nothing after it was sent. Wait a minute, then run the same command again; "
                  "it only does what is still missing.")
            break
        ok += 1
    wallet = None
    print("\nDone: {} of {} setting(s) set.".format(ok, len(txs)))


if __name__ == "__main__":
    main()
