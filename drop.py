#!/usr/bin/env python3
"""Run a drop: one key entry, one or more wallets sending side by side.

  python drop.py config.json <run folder>            # dry run: checks everything, sends nothing
  python drop.py config.json <run folder> --live     # asks for the signing secret, then sends

The run folder comes from build.py: one sub-folder per sending wallet, each with its own list and its
own log. One key signs for every wallet (the others name it as their regular key).

To carry on after a stop, run the SAME command on the SAME run folder. The log in that folder is the
only record of who was paid: never rebuild the list for a drop that has started, and never delete
send_log.csv.
"""
import argparse
import csv
import json
import os
import sys
import threading
import time
from decimal import Decimal

import engine as E
import keys as K
import ledgerlib as L


def load_items(cfg, run_dir):
    """Read and check every wallet's list. Returns {label: [items]}."""
    tokens = {(t["currency"], t["issuer"]): t["name"] for t in cfg["tokens"]}
    never = L.read_exclude(cfg)
    bj = os.path.join(run_dir, "build.json")
    if not os.path.isfile(bj):
        L.die("{} is not a run folder made by build.py (no build.json)".format(run_dir))
    built = json.load(open(bj, encoding="utf-8")).get("wallets", {})
    now = {w["label"]: w["address"] for w in cfg["wallets"]}
    if built != now:
        L.die("the sending wallets in the config are not the ones this run was built for ({}). A wallet's share "
              "would be dropped or sent from the wrong wallet. Restore the config, or build a new run.".format(
                  ", ".join("{}={}".format(k, v) for k, v in sorted(built.items()))))
    seen, out = set(), {}
    for w in cfg["wallets"]:
        path = os.path.join(run_dir, w["label"], "approved.csv")
        if not os.path.isfile(path):
            L.die("no list for {} at {}. Build the run first.".format(w["label"], path))
        items = []
        with open(path, newline="", encoding="utf-8") as f:
            for n, r in enumerate(csv.DictReader(f), 2):
                where = "{} line {}".format(path, n)
                if any(r.get(k) is None for k in ("address", "amount", "currency", "issuer")):
                    L.die("{}: missing a column".format(where))
                amt = L.parse_amount(r["amount"])
                key = (r["currency"], r["issuer"])
                if not L.valid_address(r["address"]):
                    L.die("{}: bad address".format(where))
                if amt is None:
                    L.die("{}: bad amount".format(where))
                if key not in tokens:
                    L.die("{}: token is not in the config".format(where))
                if r["address"] in never or r["address"] == r["issuer"]:
                    L.die("{}: {} is on the never-pay list".format(where, r["address"]))
                if (r["address"], key) in seen:
                    L.die("{}: {} is listed twice for {}".format(where, r["address"], tokens[key]))
                seen.add((r["address"], key))
                items.append({"address": r["address"], "amount": amt, "currency": key[0], "issuer": key[1],
                              "name": tokens[key]})
        out[w["label"]] = items
    return out


def settle(ledger, sub, tag, write=True, retry_failed=False):
    """Work out who is finished from the log, settling earlier unknown payments against the ledger.
    Returns (done, unknown): done is the set of (address, token) that must not be paid again;
    unknown counts payments whose outcome no server could prove yet."""
    token_of, last, first_of = {}, {}, {}
    for r in L.read_log(sub):
        h = r["tx_hash"]
        note = r["note"].split()
        if h not in token_of:
            if note[:1] not in (["batch"], ["single"]):
                L.die("{}: the first row of payment {} does not name its token. The log is damaged.".format(L.log_path(sub), h[:16]))
            token_of[h] = note[-1]      # the first row of a payment carries its token
            first_of[h] = r["ledger_index"] if r["status"] == "PENDING" and r["ledger_index"].isdigit() else None
        last[h] = r
    done, unknown = set(), 0
    for h, r in last.items():
        st, res = r["status"], r["result"]
        if st == "PENDING":
            status, f = L.wait_for_result(ledger, h, r["last_ledger"], timeout=60 if write else 0, poll=3,
                                          first_ledger=first_of.get(h))
            if status == "PENDING":
                unknown += 1
                done.add((r["address"], token_of[h]))     # unknown is never treated as unpaid
                continue
            st = "NOTAPPLIED" if status == "EXPIRED" else status
            res = f.get("result", "not applied")
            if write:
                L.append_log(sub, {"address": r["address"], "amount": r["amount"], "tx_hash": h,
                                   "last_ledger": r["last_ledger"], "status": st, "result": res,
                                   "ledger_index": f.get("ledger_index", ""),
                                   "delivered": str(f.get("delivered", "")), "note": "settled on restart"})
        if st == "FAILED" and not L.final_result(res) and res != "telBLACKLISTED":
            unknown += 1        # a "failed" row without a real ledger result proves nothing
            done.add((r["address"], token_of[h]))
        elif st == "SUCCESS":
            done.add((r["address"], token_of[h]))
        elif st == "FAILED":
            # Final when the receiving wallet refused it. Failures that could be the token's or the
            # sender's fault are final too, unless the user says the cause is fixed (--retry-failed).
            # Any other failure was never the receiver's doing and is always tried again.
            if res in E.RECEIVER_FINAL or (res in E.AMBIGUOUS and not retry_failed):
                done.add((r["address"], token_of[h]))
    if unknown:
        print("{}{} earlier payment(s) not confirmed yet".format(tag, unknown))
    return done, unknown


def token_checks(ledger, cfg):
    """Problems with the tokens themselves that would make every payment fail."""
    problems = []
    for t in cfg["tokens"]:
        info = ledger.account_info(t["issuer"])
        if info is None:
            problems.append("{}: the issuer is not on the ledger".format(t["name"]))
            continue
        if int(info["account_data"].get("TransferRate", 0) or 0) > 1000000000:
            problems.append("{}: this token has a transfer fee. Direct airdrops of tokens with a transfer fee are "
                            "not supported by this tool".format(t["name"]))
        if info.get("account_flags", {}).get("globalFreeze"):
            problems.append("{}: the issuer has frozen this token (global freeze)".format(t["name"]))
    return problems


def network_checks(cfg):
    """Every server must be on the same network, and Batch must be switched on there."""
    from xrpl.models.requests import Feature, ServerInfo
    led = L.Ledger(cfg["servers"])
    ids, batch = set(), None
    for c, url in zip(led.clients, led.servers):
        try:
            ids.add(led.request(ServerInfo(), client=c)["info"].get("network_id", 0))
        except Exception as e:
            print("  note: {} did not answer ({})".format(url, L.clean(e, 60)))
            continue
        try:
            feats = led.request(Feature(), client=c).get("features", {})
            on = any(v.get("enabled") and v.get("name") in ("Batch", "BatchV1_1") for v in feats.values())
            batch = on if batch is None else (batch and on)
        except Exception:
            pass
    problems = []
    if not ids:
        problems.append("none of the servers in the config answered")
    if len(ids) > 1:
        problems.append("the servers in the config are on different networks (network ids {}). Never mix "
                        "mainnet and test servers".format(sorted(ids)))
    if batch is None and ids:
        print("  note: no server would say whether the Batch amendment is on; that check was skipped")
    if batch is False:
        problems.append("the Batch amendment is not switched on on this network, so Batch payments cannot work")
    return problems


def main():
    ap = argparse.ArgumentParser(description="Send a built drop (dry run unless --live)")
    ap.add_argument("config")
    ap.add_argument("run_dir")
    ap.add_argument("--live", action="store_true", help="really send (asks for the secret and a typed SEND)")
    ap.add_argument("--batches", type=int, help="Batches per wallet per round, 1 to 27 (default: batches_per_wallet in the config)")
    ap.add_argument("--retry-failed", action="store_true",
                    help="also try again payments that failed with tecPATH_DRY, tecPATH_PARTIAL or tecFROZEN")
    ap.add_argument("--separate-drop", action="store_true",
                    help="start this folder even though another run folder of the same drop name has already sent payments")
    ap.add_argument("--use-existing-tickets", action="store_true",
                    help="allow the run to use (and at the end release) Tickets the wallets already hold")
    a = ap.parse_args()
    try:
        run(L.load_config(a.config), a.run_dir, a.live, a.batches, retry_failed=a.retry_failed,
            use_existing_tickets=a.use_existing_tickets, separate_drop=a.separate_drop)
    except (RuntimeError, OSError) as e:
        L.die(L.clean(e, 300))


def run(cfg, run_dir, live, batches=None, wallet=None, confirm=None, retry_failed=False, use_existing_tickets=False,
        separate_drop=False):
    """`wallet` and `confirm` exist for automated tests on a test network; leave them alone otherwise."""
    wallets, signer = cfg["wallets"], cfg["signer"]
    k = cfg["batches_per_wallet"] if batches is None else batches
    if not (1 <= k <= 27):
        L.die("Batches per wallet must be 1 to 27 (27 x 9 Tickets is the most one wallet can hold).")
    run_dir = os.path.abspath(run_dir)
    if not os.path.isdir(run_dir):
        L.die("run folder not found: {}".format(run_dir))
    lists = load_items(cfg, run_dir)
    import glob
    mine = glob.glob(os.path.join(glob.escape(run_dir), "*", "send_log.csv"))
    others = [d for d in glob.glob(os.path.join(glob.escape(os.path.dirname(run_dir)), "*_" + cfg["name"]))
              if os.path.abspath(d) != run_dir and glob.glob(os.path.join(glob.escape(d), "*", "send_log.csv"))]
    if others and not mine and not separate_drop:
        L.die("another run folder of the drop \"{}\" has already sent payments:\n  {}\nThis folder is a different list "
              "for the same drop, and knows nothing about who was paid there: sending it could pay people twice. To "
              "carry on, run drop.py on THAT folder. If this really is a separate drop, add --separate-drop.".format(
                  cfg["name"], "\n  ".join(others)))

    lock = None
    if live:    # one live run per folder: a second copy would pay the same list again
        import fcntl
        lock = open(os.path.join(run_dir, ".lock"), "w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            L.die("another live run is already working on this folder. Wait for it, or stop it first.")

    servers = cfg["servers"]
    ledger = L.Ledger(servers)
    base_r, inc_r = ledger.reserves()
    tickets_xrp = k * (E.BATCH_MAX + 1) * inc_r

    print("\n================ DROP: {} ================".format("LIVE" if live else "DRY RUN"))
    print("Memo  : {}".format(cfg["memo_text"] or "(none)"))
    print("Speed : {} Batches per wallet per round; Tickets hold up to {:.1f} XRP per wallet while it runs".format(k, tickets_xrp))
    problems = network_checks(cfg) + token_checks(ledger, cfg)
    plans, unknown_total = [], 0
    summary = {}
    for i, w in enumerate(wallets):
        sub = os.path.join(run_dir, w["label"])
        tag = "[{}] ".format(w["label"])
        items = lists[w["label"]]
        done, unknown = settle(ledger, sub, tag, write=live, retry_failed=retry_failed)
        unknown_total += unknown
        todo = [it for it in items if (it["address"], E.token_key(it)) not in done]
        info = ledger.account_info(w["address"])
        if info is None:
            L.die("{} ({}) is not on the ledger.".format(w["label"], w["address"]))
        ad = info["account_data"]
        if w["address"] != signer and ad.get("RegularKey") != signer:
            problems.append("{}: its regular key is not the signer wallet. Run setup_wallet.py for it".format(w["label"]))
        free = int(ad["Balance"]) / 1e6 - (base_r + inc_r * int(ad["OwnerCount"]))
        held = len(ledger.tickets(w["address"]))
        if held and not os.path.exists(L.log_path(sub)) and not use_existing_tickets:
            problems.append("{}: already holds {} Ticket(s) that this run did not make. The run would use them and "
                            "release the rest. If nothing else needs them, add --use-existing-tickets".format(w["label"], held))
        rounds_xrp = min(tickets_xrp, (len(todo) + len(todo) // E.BATCH_MAX + 1) * inc_r)
        fee_xrp = len(todo) * 0.0002 + 1
        if todo and free + held * inc_r < rounds_xrp + fee_xrp:
            problems.append("{}: needs about {:.1f} spare XRP (Tickets {:.1f} + fees {:.1f}), has {:.1f}".format(
                w["label"], rounds_xrp + fee_xrp, rounds_xrp, fee_xrp, free + held * inc_r))
        lines = {(l["currency"], l["account"]): l for l in ledger.lines(w["address"])}
        need = {}
        for it in todo:
            key = (it["currency"], it["issuer"])
            need[key] = need.get(key, Decimal(0)) + it["amount"]
            s = summary.setdefault(key, {"name": it["name"], "n": 0, "total": Decimal(0), "max": Decimal(0)})
            s["n"] += 1
            s["total"] += it["amount"]
            s["max"] = max(s["max"], it["amount"])
        for key, n in need.items():
            line = lines.get(key)
            have = Decimal(line["balance"]) if line else Decimal(0)
            name = summary[key]["name"]
            if have < n:
                problems.append("{}: needs {} {} but holds {}".format(w["label"], L.fmt(n), name, L.fmt(have)))
            if line and (line.get("freeze_peer") or line.get("freeze")):
                problems.append("{}: its {} trust line is frozen".format(w["label"], name))
        print("{:<8} {}  to pay {:>6} of {:>6}  spare XRP {:.1f}".format(w["label"], w["address"], len(todo), len(items), free))
        # each wallet starts on a different server, so the load is spread
        plans.append({"w": w, "sub": sub, "tag": tag, "todo": todo,
                      "srv": servers[i % len(servers):] + servers[:i % len(servers)]})
    total = sum(len(p["todo"]) for p in plans)
    if summary:
        print("\nWhat will be sent:")
    for key, s in summary.items():
        print("  {:<12} {:>6} payment(s)  total {}  largest single payment {}".format(
            s["name"], s["n"], L.fmt(s["total"]), L.fmt(s["max"])))
        print("  {:<12} issuer {}".format("", key[1]))
    print("Payments to make: {}".format(total))
    if unknown_total:
        problems.append("{} payment(s) from an earlier run are not confirmed yet. {}".format(
            unknown_total, "Wait a few minutes and run again; if it keeps happening, add a server with more history"
            if live else "A --live run settles them before it sends anything"))
    if problems:
        print("\nCANNOT START:")
        for p in problems:
            print("  " + p)
        sys.exit(1)
    if total == 0:
        print("Nothing left to send.")
        return {}
    if not live:
        print("\nDRY RUN: nothing was sent. Add --live to send.")
        return {}

    if wallet is None:
        sinfo = ledger.account_info(signer)
        if sinfo is None:
            L.die("The signer wallet is not on the ledger.")
        wallet = K.load_wallet(signer, sinfo["account_data"].get("RegularKey"),
                               bool(sinfo.get("account_flags", {}).get("disableMasterKey")))
    key_addr = K.key_address(wallet)
    for p in plans:     # the key just entered must really be able to sign for every wallet
        a = p["w"]["address"]
        if a != signer and p["todo"] and key_addr != signer:
            L.die("You entered the signer's regular key, but {} trusts the signer's own key. Enter the signer "
                  "wallet's own secret. Nothing sent.".format(p["w"]["label"]))
    print("About to send {} payment(s) from {} wallet(s). This cannot be undone.".format(total, sum(1 for p in plans if p["todo"])))
    ask = confirm or (lambda: input("Type SEND to confirm: ").strip())
    if ask() != "SEND":
        sys.exit("Cancelled. Nothing sent.")

    results, freed = {}, {}

    def work(p):
        w = p["w"]
        sw = K.signer_for(wallet, w["address"])
        c = {"sender": w["address"], "memo_text": cfg["memo_text"], "max_fee_drops": cfg["max_fee_drops"],
             "batch_max_fee_drops": cfg["batch_max_fee_drops"], "ticket_lls_ahead": cfg["ticket_lls_ahead"],
             "tag": p["tag"]}
        led = L.Ledger(p["srv"])
        try:
            results[w["label"]] = E.run_tickets(led, c, sw, p["sub"], p["todo"], batches_per_round=k)
        except BaseException as e:      # the log is the truth; report that something broke
            results[w["label"]] = (None, None, None, "stopped on an error: {}".format(L.clean(e, 200)))
            return
        if cfg.get("release_leftover_tickets", True) and not results[w["label"]][3]:
            try:    # a finished wallet gives back the XRP of any Ticket it did not use
                freed[w["label"]] = E.release_tickets(led, c, sw)
            except Exception as e:
                freed[w["label"]] = (0, "unknown ({})".format(L.clean(e, 60)))

    for p in plans:
        if p["todo"]:
            L.start_log(p["sub"])
    t0 = time.time()
    threads = [threading.Thread(target=work, args=(p,), daemon=True) for p in plans if p["todo"]]
    for t in threads:
        t.start()
    try:
        while any(t.is_alive() for t in threads):
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\nStopped by you. Payments already offered may still land; all are logged. Run the same command again to carry on.")
        sys.exit(1)
    wallet = None
    el = time.time() - t0
    print("\n================ RESULT ================")
    sent_all = 0
    for p in plans:
        label = p["w"]["label"]
        if label not in results:
            continue
        s, sk, left, stop = results[label]
        if s is None:   # count from the log
            rows = {}
            for r in L.read_log(p["sub"]):
                rows[r["tx_hash"]] = r["status"]
            s = "?"
            print("{:<8} {}   (log shows {} paid in total)".format(label, stop, sum(1 for v in rows.values() if v == "SUCCESS")))
            continue
        sent_all += s
        fr = freed.get(label)
        print("{:<8} sent {:>6}  failed {:>4} (see send_log.csv)  left {:>5}  Tickets held {}{}{}".format(
            label, s, sk, len(left), fr[1] if fr else len(ledger.tickets(p["w"]["address"])),
            " (freed {})".format(fr[0]) if fr and fr[0] else "", "\n         STOPPED: " + str(stop) if stop else ""))
    print("Total sent {} in {:.0f}s ({:.1f} payments/s)".format(sent_all, el, sent_all / el if el else 0))
    if any(r[3] for r in results.values()):
        print("Something stopped early. Run the same command on the same folder to carry on; it skips everyone already paid.")
    if lock:
        lock.close()
    return results


if __name__ == "__main__":
    main()
