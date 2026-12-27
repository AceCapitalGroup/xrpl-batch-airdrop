#!/usr/bin/env python3
"""Free leftover Tickets on a wallet, so the XRP they reserve comes back.

  python free_tickets.py config.json rWALLET           # dry run: shows what is held
  python free_tickets.py config.json rWALLET --live    # asks for the key, then frees them

A Ticket cannot be cancelled. The ledger releases it only when it is used, so each one is spent on an
AccountSet that changes nothing (no flags, no fields), at the normal network fee. drop.py does this by
itself when a wallet finishes; this tool is for a run that was stopped and will not be carried on.
"""
import argparse
import sys

import engine as E
import keys as K
import ledgerlib as L


def main():
    ap = argparse.ArgumentParser(description="Free leftover Tickets (dry run unless --live)")
    ap.add_argument("config")
    ap.add_argument("account")
    ap.add_argument("--live", action="store_true")
    a = ap.parse_args()
    cfg = L.load_config(a.config, need_tokens=False)
    if not L.valid_address(a.account):
        L.die("that is not a valid XRPL address")
    try:
        run(a, cfg)
    except (RuntimeError, OSError) as e:
        L.die(L.clean(e, 300))


def run(a, cfg):
    ledger = L.Ledger(cfg["servers"])
    info = ledger.account_info(a.account)
    if info is None:
        L.die("that account is not on the ledger")
    ad = info["account_data"]
    held = ledger.tickets(a.account)
    inc = ledger.reserves()[1]
    print("\nWallet  : {}".format(a.account))
    print("XRP     : {:.6f}".format(int(ad["Balance"]) / 1e6))
    print("Tickets : {} held, reserving {:.1f} XRP".format(len(held), inc * len(held)))
    if not held:
        print("\nNothing to free.")
        return
    if not a.live:
        print("\nDRY RUN: nothing was sent. --live would free {} Ticket(s).".format(len(held)))
        return
    print("\nThis frees ALL {} Ticket(s) on the wallet, including any you reserved for something else.".format(len(held)))
    print("No payment is made and no setting changes.")
    wallet = K.load_wallet(a.account, ad.get("RegularKey"), bool(info.get("account_flags", {}).get("disableMasterKey")))
    if input("Type FREE to confirm: ").strip() != "FREE":
        sys.exit("Cancelled. Nothing sent.")
    freed, left = E.release_tickets(ledger, {"sender": a.account, "tag": "", "max_fee_drops": cfg["max_fee_drops"]}, wallet)
    wallet = None
    if left:
        print("\nSome were not freed (busy network). Run the same command again for the rest.")
    print("\nDone: {} freed. Tickets still held: {}.".format(freed, left))


if __name__ == "__main__":
    main()
