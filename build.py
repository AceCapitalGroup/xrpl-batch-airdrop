#!/usr/bin/env python3
"""Build the list for a drop. Reads the ledger only; signs and sends nothing.

  python build.py config.json                      # pay EVERY trust line of every token in the config
  python build.py config.json --list mylist.csv    # pay your own list (columns: address, amount, token)
  python build.py config.json --check-accounts     # also look up every receiving account (slower)

Trust-line mode pays every wallet that has a trust line for the token, including wallets that hold
none of it, exchanges and pool accounts. Put the ones you do not want in never_pay or exclude_file.

It takes one snapshot of every trust line of each token, in one pass over the issuer's lines, and
keeps the wallets that can take the amount: the line has room and is not frozen. That is the bulk
pre-flight; no receiving wallet is looked up one by one unless you ask with --check-accounts, which
also drops accounts that need a destination tag or only accept deposits they authorised.

Payments are dealt out to the sending wallets in turn, so each wallet carries an equal share of every
token. Writes <runs_dir>/<stamp>_<name>/<LABEL>/approved.csv, one folder per sending wallet.

Build ONCE per drop. The record of who was paid lives in the run folder, so a new build knows nothing
about payments already made from an earlier one.
"""
import argparse
import csv
import glob
import json
import os
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from decimal import Decimal, ROUND_DOWN

import ledgerlib as L

REAL_ERRORS = ("actNotFound", "actMalformed", "invalidParams", "lgrNotFound")


def rpc(servers, method, params, state={"i": 0}):
    last = ""
    for t in range(8):
        s = servers[state["i"] % len(servers)]
        try:
            req = urllib.request.Request(s, json.dumps({"method": method, "params": [params]}).encode(),
                                         {"Content-Type": "application/json"})
            r = json.load(urllib.request.urlopen(req, timeout=40))["result"]
            if "error" not in r or r["error"] in REAL_ERRORS:
                return r
            last = L.clean(r["error"], 40)
        except Exception as e:
            last = type(e).__name__
        print("  ({} did not answer {}: {}; trying again)".format(s, method, last), flush=True)
        state["i"] += 1
        time.sleep(1.5 + t)
    L.die("the servers did not answer ({}: {}). Check the \"servers\" list in the config.".format(method, last))


def lines(servers, account, ledger_index, what):
    got, marker = [], None
    while True:
        p = {"account": account, "ledger_index": ledger_index, "limit": 400}
        if marker:
            p["marker"] = marker
        r = rpc(servers, "account_lines", p)
        if "lines" not in r:
            L.die("{} {} is not on the ledger ({})".format(what, account, L.clean(r.get("error"), 30)))
        got += r["lines"]
        marker = r.get("marker")
        if not marker:
            return got


def auto_amount(low, share):
    """Largest amount, cut to 6 significant digits, that `share` payments can be made from `low`."""
    if share <= 0 or low <= 0:
        return Decimal(0)
    x = low / share
    return x.quantize(Decimal(1).scaleb(x.adjusted() - 5), rounding=ROUND_DOWN)


def read_list(path, cfg):
    """The user's own list: {(token name, address): amount}."""
    if not os.path.isfile(path):
        L.die("list file not found: {}".format(path))
    by_name = {t["name"]: t for t in cfg["tokens"]}
    only = cfg["tokens"][0]["name"] if len(cfg["tokens"]) == 1 else None
    own = {}
    try:
        with open(path, newline="", encoding="utf-8-sig") as f:
            rd = csv.DictReader(f)
            heads = [(h or "").strip().lower() for h in (rd.fieldnames or [])]
            if "address" not in heads or "amount" not in heads:
                L.die("{} must be a comma-separated file whose first line names the columns: address,amount,token".format(path))
            if "token" not in heads and only is None:
                L.die("{} needs a \"token\" column, because the config has more than one token".format(path))
            for n, raw in enumerate(rd, 2):
                r = {(k or "").strip().lower(): (v or "").strip() for k, v in raw.items() if k is not None and (isinstance(v, str) or v is None)}
                where = "{} line {}".format(path, n)
                if None in raw:
                    L.die("{}: more fields than the header line has. Amounts must not contain commas.".format(where))
                if not r.get("address") or r["address"].startswith("#"):
                    continue
                name = r.get("token") or only
                if name not in by_name:
                    L.die("{}: token \"{}\" is not a token name in the config".format(where, L.clean(name, 30)))
                if not L.valid_address(r["address"]):
                    L.die("{}: \"{}\" is not a valid XRPL address".format(where, L.clean(r["address"], 40)))
                amt = L.parse_amount(r["amount"])
                if amt is None:
                    L.die("{}: amount \"{}\" is not valid. Use a plain number above zero with a dot for decimals "
                          "and no commas (at most 15 digits)".format(where, L.clean(r["amount"], 30)))
                if (name, r["address"]) in own:
                    L.die("{}: {} is listed twice for {}".format(where, r["address"], name))
                own[(name, r["address"])] = amt
    except UnicodeDecodeError:
        L.die("{} is not UTF-8 text. Save it as \"CSV UTF-8\" and try again.".format(path))
    if not own:
        L.die("{} has no payment rows".format(path))
    return own


def account_problems(servers, addresses, led):
    """Look up each account once: {address: reason} for the ones a payment would bounce off."""
    def one(a):
        r = rpc(servers, "account_info", {"account": a, "ledger_index": led})
        if "account_data" not in r:
            return a, "account not found"
        f = r.get("account_flags", {})
        if f.get("requireDestinationTag"):
            return a, "needs a destination tag"
        if f.get("depositAuth"):
            return a, "only accepts authorised deposits"
        return a, None
    bad, n = {}, 0
    with ThreadPoolExecutor(max_workers=6) as ex:
        for a, why in ex.map(one, addresses):
            n += 1
            if why:
                bad[a] = why
            if n % 500 == 0 or n == len(addresses):
                sys.stdout.write("\r  accounts checked {}/{}".format(n, len(addresses)))
                sys.stdout.flush()
    print("")
    return bad


def main():
    ap = argparse.ArgumentParser(description="Build a drop list (reads the ledger, sends nothing)")
    ap.add_argument("config")
    ap.add_argument("--list", help="CSV of your own payments: address, amount, token (a token name from the config)")
    ap.add_argument("--check-accounts", action="store_true", help="look up every receiving account too")
    ap.add_argument("--again", action="store_true",
                    help="build even though an earlier run of this drop has already sent payments")
    a = ap.parse_args()
    cfg = L.load_config(a.config)
    for t in cfg["tokens"]:
        if not a.list and "amount" not in t:
            L.die("token {}: needs an \"amount\" (a number, or \"auto\")".format(t["name"]))
    started = [d for d in glob.glob(os.path.join(glob.escape(cfg["runs_dir"]), "*_" + cfg["name"]))
               if glob.glob(os.path.join(glob.escape(d), "*", "send_log.csv"))]
    if started and not a.again:
        L.die("an earlier run of \"{}\" has already sent payments:\n  {}\nTo carry on with it, run drop.py on THAT "
              "folder. A new list knows nothing about who was already paid and would pay them again. If you really "
              "want a separate new drop, change \"name\" in the config (or add --again here and --separate-drop when sending).".format(cfg["name"], "\n  ".join(started)))
    servers = [s if s.endswith("/") else s + "/" for s in cfg["servers"]]
    wallets = cfg["wallets"]
    never = L.read_exclude(cfg)
    own_list = read_list(a.list, cfg) if a.list else {}
    led = rpc(servers, "ledger", {"ledger_index": "validated"})["ledger_index"]
    print("Snapshot ledger {}".format(led))

    held = {w["label"]: {(l["currency"], l["account"]): Decimal(l["balance"])
                         for l in lines(servers, w["address"], led, "sending wallet " + w["label"])} for w in wallets}
    per = {w["label"]: [] for w in wallets}
    report, short, dropped = [], [], []
    for t in cfg["tokens"]:
        info = rpc(servers, "account_info", {"account": t["issuer"], "ledger_index": led})
        if "account_data" not in info:
            L.die("{}: the issuer {} is not on the ledger".format(t["name"], t["issuer"]))
        if int(info["account_data"].get("TransferRate", 0) or 0) > 1000000000:
            L.die("{}: this token has a transfer fee. Direct airdrops of tokens with a transfer fee are not "
                  "supported by this tool.".format(t["name"]))
        flags = info.get("account_flags", {})
        if flags.get("globalFreeze"):
            L.die("{}: the issuer has frozen this token (global freeze). Nothing could be delivered.".format(t["name"]))
        if not flags.get("defaultRipple"):
            print("  WARNING {}: the issuer does not have Default Ripple on. Payments between holders may fail "
                  "(tecPATH_DRY). Test with a small --list first.".format(t["name"]))
        all_lines = [l for l in lines(servers, t["issuer"], led, "issuer of " + t["name"]) if l["currency"] == t["currency"]]
        if not all_lines:
            L.die("{}: no trust lines found for currency {} at issuer {}. Check the currency code (capital and "
                  "small letters matter) and the issuer.".format(t["name"], t["currency"], t["issuer"]))
        bad = [l["account"] for l in all_lines if not L.valid_address(l["account"])]
        if bad:
            L.die("{}: a server returned an invalid address ({}). Do not trust that server.".format(t["name"], L.clean(bad[0], 40)))
        auto = t.get("amount") == "auto"
        if a.list:
            amt = None
        elif auto:   # equal split of what the wallets hold: the smallest wallet's holding sets the amount
            cnt = sum(1 for l in all_lines if l["account"] not in never)
            low = min(held[w["label"]].get((t["currency"], t["issuer"]), Decimal(0)) for w in wallets)
            amt = auto_amount(low, -(-cnt // len(wallets)))
            if "max_amount" in t:
                amt = min(amt, Decimal(str(t["max_amount"])))
            if not L.amount_ok(amt):
                short.append("{}: the sending wallets hold too little to split ({} in the smallest)".format(t["name"], L.fmt(low)))
                continue
        else:
            amt = Decimal(str(t["amount"]))
        n = no_room = frozen = excluded = 0
        targets = {}
        for l in all_lines:
            n += 1
            addr = l["account"]
            pay = own_list.get((t["name"], addr)) if a.list else amt
            if pay is None:
                continue
            if addr in never or addr == t["issuer"]:
                excluded += 1
                dropped.append((addr, t["name"], "excluded"))
                continue
            if l.get("freeze") or l.get("freeze_peer"):
                frozen += 1
                dropped.append((addr, t["name"], "trust line frozen"))
                continue
            holds = -Decimal(l["balance"])                  # the issuer's view: negative means the holder has it
            if Decimal(l["limit_peer"]) - holds < pay:      # no room left on the holder's line
                no_room += 1
                dropped.append((addr, t["name"], "no room on the trust line"))
                continue
            targets[addr] = pay
        if a.list:
            on_ledger = {l["account"] for l in all_lines}
            for (name, addr) in own_list:
                if name == t["name"] and addr not in on_ledger:
                    dropped.append((addr, name, "no trust line"))
        if a.check_accounts and targets:
            for addr, why in account_problems(servers, sorted(targets), led).items():
                dropped.append((addr, t["name"], why))
                del targets[addr]
        for k, addr in enumerate(sorted(targets)):       # fixed order: a rebuild deals the same way
            w = wallets[k % len(wallets)]
            per[w["label"]].append({"address": addr, "amount": L.fmt(targets[addr]), "note": t["name"],
                                    "currency": t["currency"], "issuer": t["issuer"]})
        for w in wallets:
            need = sum(Decimal(r["amount"]) for r in per[w["label"]] if r["currency"] == t["currency"] and r["issuer"] == t["issuer"])
            have = held[w["label"]].get((t["currency"], t["issuer"]), Decimal(0))
            if have < need:
                short.append("{} needs {} {} but holds {}".format(w["label"], L.fmt(need), t["name"], L.fmt(have)))
        total = sum(targets.values(), Decimal(0))
        report.append([t["name"], n, len(targets), no_room, frozen, excluded, L.fmt(total)])
        each = "own list" if a.list else L.fmt(amt) + " each" + (" (auto)" if auto else "")
        print("  {:<10} lines {:>6}  pay {:>6}  {}  total {}  | no room {}  frozen {}  excluded {}".format(
            t["name"], n, len(targets), each, L.fmt(total), no_room, frozen, excluded), flush=True)

    print("Payments: {}   per wallet: {}".format(sum(r[2] for r in report),
                                                ", ".join("{} {}".format(k, len(v)) for k, v in per.items())))
    if short:
        print("\nNOT ENOUGH TOKENS, list not written:")
        for s in short:
            print("  " + s)
        sys.exit(1)
    if not any(per.values()):
        L.die("nobody to pay; list not written. See the reasons above.")
    run_dir = os.path.join(cfg["runs_dir"], "{}_{}".format(datetime.now().strftime("%Y-%m-%d_%H%M%S"), cfg["name"]))
    for label, rows in per.items():
        os.makedirs(os.path.join(run_dir, label), exist_ok=True)
        with open(os.path.join(run_dir, label, "approved.csv"), "w", newline="", encoding="utf-8") as f:
            wr = csv.DictWriter(f, fieldnames=["address", "amount", "note", "currency", "issuer"])
            wr.writeheader()
            wr.writerows(rows)
    with open(os.path.join(run_dir, "not_paid.csv"), "w", newline="", encoding="utf-8") as f:
        wr = csv.writer(f)
        wr.writerow(["address", "token", "reason"])
        wr.writerows(dropped)
    with open(os.path.join(run_dir, "build.json"), "w", encoding="utf-8") as f:
        json.dump({"ledger": led, "tokens": report, "wallets": {w["label"]: w["address"] for w in wallets}}, f, indent=1)
    print("\nList written: {}".format(run_dir))
    print("Left out, with the reason for each: {}".format(os.path.join(run_dir, "not_paid.csv")))
    print("\nNext, the dry run:\n  python drop.py {} {}".format(os.path.abspath(a.config), run_dir))


if __name__ == "__main__":
    main()
