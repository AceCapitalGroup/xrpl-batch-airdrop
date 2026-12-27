"""The send engine: many Batch transactions in the same ledger from one wallet, using Tickets.

A Batch (XLS-56) holds 2 to 8 payments under one signature. A Ticket is a reserved sequence number
that can be used in any order, so Batches from one wallet no longer wait for each other. Each Batch
and each payment inside it uses its own Ticket (payments + 1 Tickets per Batch), and a whole round
of Batches is offered to the network at once.

Safety model:
  * every payment is logged PENDING with its own transaction ID and its last ledger BEFORE it is
    submitted, so a crash or Ctrl+C cannot hide a payment that was offered;
  * a payment is only ever sent again after a server has PROVEN it never applied: the server must
    say it searched every ledger the payment could have been in. "Not found" alone is never
    enough, because a server can be behind or can have dropped old ledgers. Until there is proof,
    the payment stays PENDING and the run stops rather than guess;
  * Batches run in "independent" mode: a payment that fails does not stop the others;
  * no fee is ever signed above the caps in the config, whatever a server reports;
  * never a partial payment, never a path, never SendMax: a direct transfer of the exact amount.
"""
import time
from decimal import Decimal

import ledgerlib as L
from ledgerlib import out

BATCH_MAX = 8        # ledger limit: 2 to 8 inner transactions per Batch
TICKET_MAX = 250     # ledger limit: Tickets one account can hold
RELEASE_MAX_FEE = 2000
# Failures that can only be the receiving wallet's doing. Final: that wallet is not tried again.
RECEIVER_FINAL = {"tecNO_DST", "tecNO_DST_INSUF_XRP", "tecDST_TAG_NEEDED", "tecNO_PERMISSION",
                  "tecNO_LINE", "tecNO_AUTH", "telBLACKLISTED"}
# Failures that are usually the receiver (line closed or full since the list was built) but can also
# mean something is wrong with the token or the sending wallet. One of these is skipped and the run
# carries on; a round where most payments fail this way stops the run.
AMBIGUOUS = {"tecPATH_DRY", "tecPATH_PARTIAL", "tecFROZEN"}
SKIPPABLE = RECEIVER_FINAL | AMBIGUOUS


def token_key(it):
    """How a payment's token is written in the log: currency/issuer."""
    return "{}/{}".format(it["currency"], it["issuer"])


def _memos(cfg):
    from xrpl.models.transactions import Memo
    from xrpl.utils import str_to_hex
    return [Memo(memo_data=str_to_hex(cfg["memo_text"]))] if cfg.get("memo_text") else None


def _amount(it):
    from xrpl.models.amounts import IssuedCurrencyAmount
    return IssuedCurrencyAmount(currency=it["currency"], issuer=it["issuer"], value=L.fmt(it["amount"]))


def _delivered_ok(d, it):
    return (isinstance(d, dict) and d.get("currency") == it["currency"] and d.get("issuer") == it["issuer"]
            and Decimal(d.get("value", "0")) == it["amount"])


def _plain_fee(ledger, cap):
    """Fee for one plain transaction right now, or None if the network wants more than the cap."""
    base, open_fee = ledger.fees()
    fee = max(base, open_fee, 10)
    return fee if fee <= cap else None


def _wait_fee(ledger, cfg, cap, cost, what, limit=600):
    """Wait until the network's price for `what` is within the cap. `cost(base, open_fee)` gives the
    price. Nothing is signed while waiting. Returns the fee, or None after `limit` seconds."""
    waited = 0
    while True:
        try:
            fee = cost(*ledger.fees())
        except Exception as e:
            fee, why = None, "servers busy ({})".format(L.clean(e, 60))
        else:
            if fee <= cap:
                return fee
            why = "network fee for {} is {} drops, above the cap {}".format(what, fee, cap)
        if waited >= limit:
            return None
        if waited % 60 == 0:
            out(cfg["tag"] + "    waiting: {}".format(why))
        time.sleep(10)
        waited += 10


def _submit_all(ledger, signed, start=0):
    """Offer one signed transaction to the servers, starting at `start`, until one takes it. The
    same signed transaction always has the same ID, so offering it again is safe. Returns the first
    answer that is not a refusal of the receiver."""
    from xrpl.transaction import submit
    answer = None
    for j in range(len(ledger.clients)):
        try:
            answer = submit(signed, ledger.clients[(start + j) % len(ledger.clients)]).result.get("engine_result")
        except Exception:
            continue
        if answer != "telBLACKLISTED":
            break
    return answer


# ------------------------------------------------------------------ one payment by itself

def send_one(ledger, cfg, wallet, run_dir, it):
    """One plain payment on the account's normal sequence. Used for a single payment left over, and
    for a group that every server refused. Returns (OK | SKIP | RETRY | STOP, info)."""
    from xrpl.models.transactions import Payment
    from xrpl.transaction import sign

    fee = _wait_fee(ledger, cfg, int(cfg["max_fee_drops"]), lambda b, o: max(b, o, 10), "a payment")
    if fee is None:
        return "STOP", "network fee stayed above max_fee_drops for 10 minutes; nothing sent for this wallet"
    try:
        info = ledger.account_info(cfg["sender"], "current")
        cur = int(info["ledger_current_index"])
        tx = Payment(account=cfg["sender"], destination=it["address"], amount=_amount(it), memos=_memos(cfg),
                     sequence=int(info["account_data"]["Sequence"]), fee=str(fee), last_ledger_sequence=cur + 20)
    except Exception as e:
        return "STOP", "servers busy; nothing sent for this wallet, run again later ({})".format(L.clean(e, 80))
    signed = sign(tx, wallet)
    h = signed.get_hash()
    row = {"address": it["address"], "amount": L.fmt(it["amount"]), "tx_hash": h, "last_ledger": cur + 20}
    note = "single " + token_key(it)
    L.append_log(run_dir, dict(row, status="PENDING", result="submitted", note=note, ledger_index=cur))
    prelim = _submit_all(ledger, signed, ledger.i)
    status, f = L.wait_for_result(ledger, h, cur + 20, first_ledger=cur)
    if status == "PENDING":
        return "STOP", "no final result after 3 minutes; run again later to settle it (it is logged)"
    if status == "EXPIRED":     # proven absent
        if prelim == "telBLACKLISTED":      # the servers refuse this receiver; nothing was sent
            L.append_log(run_dir, dict(row, status="FAILED", result="telBLACKLISTED", note=note))
            return "SKIP", "telBLACKLISTED (receiver refused by the servers; nothing sent)"
        L.append_log(run_dir, dict(row, status="NOTAPPLIED", result="not applied", note=note))
        return "RETRY", "not applied ({})".format(prelim)
    ok = status == "SUCCESS"
    if ok and not _delivered_ok(f.get("delivered"), it):
        note = "DELIVERED AMOUNT MISMATCH: {}".format(L.clean(f.get("delivered")))
    L.append_log(run_dir, dict(row, status=status, result=f.get("result"), ledger_index=f.get("ledger_index", ""),
                               delivered=str(f.get("delivered", "")), note=note))
    if ok:
        return ("STOP", note) if note.startswith("DELIVERED") else ("OK", "ledger {}".format(f.get("ledger_index")))
    if f.get("result") in SKIPPABLE:
        return "SKIP", f.get("result")
    return "STOP", "{} failed with {}".format(it["address"], f.get("result"))


# ------------------------------------------------------------------ Tickets

def ensure_tickets(ledger, cfg, wallet, want):
    """Make sure the wallet holds at least `want` Tickets. Creates only the ones that are missing.
    Returns the Tickets held."""
    from xrpl.models.transactions import TicketCreate
    from xrpl.transaction import sign

    want = min(want, TICKET_MAX)
    base_r, inc_r = ledger.reserves()
    for _ in range(6):
        have = ledger.tickets(cfg["sender"])
        if len(have) >= want:
            return have
        need_n = want - len(have)
        for _ in range(12):     # the reserve of Tickets just used comes back a ledger later: wait for it
            v = ledger.account_info(cfg["sender"])["account_data"]
            free = int(v["Balance"]) - int((base_r + inc_r * (int(v["OwnerCount"]) + need_n)) * 1000000)
            if free >= 200000:
                break
            time.sleep(4)
        else:
            raise RuntimeError("not enough spare XRP for {} Tickets ({:.2f} XRP short); add XRP or lower "
                               "batches_per_wallet".format(need_n, (200000 - free) / 1e6))
        fee = _wait_fee(ledger, cfg, int(cfg["max_fee_drops"]), lambda b, o: max(b, o, 10), "reserving Tickets")
        if fee is None:
            raise RuntimeError("network fee stayed above max_fee_drops for 10 minutes while reserving Tickets")
        info = ledger.account_info(cfg["sender"], "current")
        cur = int(info["ledger_current_index"])
        tx = TicketCreate(account=cfg["sender"], ticket_count=need_n, sequence=int(info["account_data"]["Sequence"]),
                          fee=str(fee), last_ledger_sequence=cur + 10)
        signed = sign(tx, wallet)
        answer = _submit_all(ledger, signed, ledger.i)
        status, f = L.wait_for_result(ledger, signed.get_hash(), cur + 10, timeout=120, poll=1, first_ledger=cur)
        if status == "PENDING":
            raise RuntimeError("could not confirm whether Tickets were reserved; run again in a minute")
        if status != "SUCCESS":
            out(cfg["tag"] + "    could not reserve Tickets ({} {}); trying again".format(answer, f.get("result", status)))
            time.sleep(4)
    raise RuntimeError("could not reserve Tickets; check the wallet's spare XRP")


def release_tickets(ledger, cfg, wallet):
    """Use up every Ticket the wallet still holds, so the XRP they reserve comes back. A Ticket cannot
    be cancelled, only used, so each one is spent on an AccountSet that changes nothing.
    Returns (freed, still_held)."""
    from xrpl.models.transactions import AccountSet
    from xrpl.transaction import sign

    held = ledger.tickets(cfg["sender"])
    if not held:
        return 0, 0
    fee = _plain_fee(ledger, min(RELEASE_MAX_FEE, int(cfg.get("max_fee_drops", RELEASE_MAX_FEE))))
    if fee is None:
        return 0, len(held)     # busy network: leave them; free_tickets.py can do it later
    cur = int(ledger.account_info(cfg["sender"], "current")["ledger_current_index"])
    lls = cur + 25
    sent = []
    for n, t in enumerate(held):
        signed = sign(AccountSet(account=cfg["sender"], sequence=0, ticket_sequence=t, fee=str(fee),
                                 last_ledger_sequence=lls), wallet)
        _submit_all(ledger, signed, n)
        sent.append(signed.get_hash())
    freed = sum(L.wait_for_result(ledger, h, lls, timeout=150, poll=2, first_ledger=cur)[0] == "SUCCESS" for h in sent)
    time.sleep(4)
    return freed, len(ledger.tickets(cfg["sender"]))


# ------------------------------------------------------------------ one round of Batches

def _account_txs(ledger, account, min_ledger):
    """Validated transactions sent by the account since min_ledger: ({id: (result, ledger, delivered)},
    last ledger the answer covers). Raises on any error answer; never returns a partial read."""
    from xrpl.models.requests import AccountTx
    seen, marker = {}, None
    while True:
        r = ledger.request(AccountTx(account=account, ledger_index_min=min_ledger, limit=400, marker=marker, forward=True))
        if "transactions" not in r:
            raise RuntimeError("account_tx gave no transaction list")
        for x in r["transactions"]:
            if not x.get("validated"):
                continue
            t = x.get("tx_json") or x.get("tx") or {}
            m = x.get("meta") or {}
            seen[x.get("hash") or t.get("hash")] = (m.get("TransactionResult"), x.get("ledger_index") or t.get("ledger_index"),
                                                    m.get("delivered_amount"))
        marker = r.get("marker")
        if not marker:
            return seen, int(r.get("ledger_index_max", 0))


def batch_fee(base, open_fee, n):
    """What the network asks for a Batch of n payments. A Batch costs (n + 2) plain transactions,
    and when the open ledger is busy that whole amount scales with the open-ledger price. A Batch
    cannot wait in the servers' queue, so it has to pay the going price or wait."""
    return max(base, open_fee, 10) * (n + 2)


def ticket_wave(ledger, cfg, wallet, run_dir, groups, tickets):
    """Send every group at once, each Batch and each payment on its own Ticket. Returns
    (results, stop): results is a list of (item, OK | SKIP | RETRY | BLOCKED, info). An item that
    is missing from the results is still unknown (its log row stays PENDING) and `stop` says so."""
    from xrpl.models.requests import Ledger as LedgerReq
    from xrpl.models.transactions import Batch, Payment
    from xrpl.models.transactions.batch import BatchFlag
    from xrpl.models.transactions.transaction import TransactionFlag
    from xrpl.transaction import sign

    cap = int(cfg["batch_max_fee_drops"])
    biggest = max(len(g) for g in groups)
    base, open_fee = ledger.fees()
    if max(base, 10) * (biggest + 2) > cap:      # even an empty ledger would refuse it: nothing is signed
        return [], ("the network's base fee for a Batch ({} drops) is above batch_max_fee_drops ({}). Nothing was "
                    "sent for this round. Raise the cap, or check the servers".format(max(base, 10) * (biggest + 2), cap))
    cur = int(ledger.request(LedgerReq(ledger_index="current"))["ledger_current_index"])
    lls = cur + int(cfg.get("ticket_lls_ahead", 8))
    memos = _memos(cfg)
    tk = list(tickets)
    wave = []
    for g in groups:
        # Pay the going price, never more than the cap. When the going price is above the cap the
        # Batch is still offered at the cap: it gets in when a ledger has room; if it does not, it is
        # proven not applied (no fee is charged) and sent again.
        fee = min(cap, batch_fee(base, open_fee, len(g)))
        outer_ticket = tk.pop(0)
        inner = [Payment(account=cfg["sender"], destination=it["address"], amount=_amount(it), memos=memos,
                         sequence=0, ticket_sequence=tk.pop(0), fee="0", signing_pub_key="",
                         flags=TransactionFlag.TF_INNER_BATCH_TXN) for it in g]
        tx = Batch(account=cfg["sender"], flags=BatchFlag.TF_INDEPENDENT, raw_transactions=inner,
                   sequence=0, ticket_sequence=outer_ticket, fee=str(fee), last_ledger_sequence=lls)
        signed = sign(tx, wallet)
        if int(signed.fee) > cap or len(signed.raw_transactions) != len(g):
            return [], "internal: a prepared Batch broke a limit; nothing sent"
        for it, r in zip(g, signed.raw_transactions):    # the signed payments must be exactly what was asked for
            if r.destination != it["address"] or Decimal(r.amount.value) != it["amount"] \
                    or r.amount.currency != it["currency"] or r.amount.issuer != it["issuer"] \
                    or r.account != cfg["sender"] or (int(r.flags or 0) & L.TF_PARTIAL_PAYMENT) \
                    or getattr(r, "paths", None) or getattr(r, "send_max", None):
                return [], "internal: a prepared payment does not match the list ({}); nothing sent".format(it["address"])
        wave.append({"signed": signed, "outer": signed.get_hash(), "items": g,
                     "hashes": [r.get_hash() for r in signed.raw_transactions]})
    for b in wave:      # log everything BEFORE anything is submitted
        for it, h in zip(b["items"], b["hashes"]):
            L.append_log(run_dir, {"address": it["address"], "amount": L.fmt(it["amount"]), "tx_hash": h,
                                   "last_ledger": lls, "status": "PENDING", "result": "submitted",
                                   "ledger_index": cur,     # first ledger it could be in: bounds the proof search
                                   "note": "batch {} {}".format(b["outer"], token_key(it))})
    answers = {}
    for n, b in enumerate(wave):    # spread the round across the servers
        b["prelim"] = _submit_all(ledger, b["signed"], n)
        answers[b["prelim"]] = answers.get(b["prelim"], 0) + 1
    out(cfg["tag"] + "    {} Batches submitted ({} payments), fee per Batch up to {} drops, answers {}".format(
        len(wave), sum(len(b["items"]) for b in wave), max(int(b["signed"].fee) for b in wave), answers))

    # Collect what the ledger says. Reads are merged, never replaced: a later read from a server that
    # is behind must not erase what an earlier read showed.
    t0 = time.time()
    seen = {}
    want = {b["outer"] for b in wave} | {h for b in wave for h in b["hashes"]}
    while time.time() - t0 < 240:
        try:
            got, upto = _account_txs(ledger, cfg["sender"], cur - 1)
            seen.update(got)
            if want <= set(seen) or upto > lls:
                break
        except Exception as e:
            out(cfg["tag"] + "    (server trouble: {}; retrying)".format(L.clean(e, 60)))
            time.sleep(5)
            continue
        time.sleep(1.5)

    # Anything the reads did not show is checked by its own ID. It counts as "did not happen" only
    # with proof (a server searched every ledger it could be in). Without proof it stays PENDING.
    seen = {h: v for h, v in seen.items() if L.final_result(v[0])}   # an answer without a real result settles nothing
    results, stop, unknown = [], None, 0
    proven_gone = {}
    for b in wave:
        if b["outer"] not in seen:
            f, absent = ledger.find_tx(b["outer"], lls, cur)
            if f is not None:
                seen[b["outer"]] = (f["result"], f["ledger_index"], None)
            proven_gone[b["outer"]] = absent and f is None
        for it, h in zip(b["items"], b["hashes"]):
            row = {"address": it["address"], "amount": L.fmt(it["amount"]), "tx_hash": h, "last_ledger": lls}
            r = seen.get(h)
            if r is None:
                if b["outer"] in seen:      # the Batch landed; did this payment land with it?
                    f, absent = ledger.find_tx(h, lls, cur)
                else:                       # a payment cannot apply without its Batch
                    f, absent = None, proven_gone[b["outer"]]
                if f is not None:
                    r = (f["result"], f["ledger_index"], f["delivered"])
                elif not absent:
                    unknown += 1    # leave it PENDING: the next start settles it
                    continue
                else:
                    why = "batch {} {}".format(b["outer"][:16], "applied without this payment" if b["outer"] in seen
                                               else "not in a ledger ({})".format(b["prelim"]))
                    L.append_log(run_dir, dict(row, status="NOTAPPLIED", result="not applied", note=why))
                    results.append((it, "BLOCKED" if b["prelim"] == "telBLACKLISTED" else "RETRY", why))
                    continue
            res, li, d = r
            ok = res == "tesSUCCESS"
            note = "batch {} {}".format(b["outer"], token_key(it))
            if ok and not _delivered_ok(d, it):
                note = "DELIVERED AMOUNT MISMATCH: {}".format(L.clean(d))
                stop = stop or note
            L.append_log(run_dir, dict(row, status="SUCCESS" if ok else "FAILED", result=res, ledger_index=li,
                                       delivered=str(d or ""), note=note))
            results.append((it, "OK" if ok else "SKIP", "ledger {}".format(li) if ok else res))
            if not ok and res not in SKIPPABLE:
                stop = stop or "{} failed with {}".format(it["address"], res)
    if unknown:
        stop = ("{} payment(s) of this round could not be confirmed either way (the servers did not have the "
                "ledgers to prove it). They stay PENDING and nothing was resent. Run again in a few minutes; if "
                "it keeps happening, add a server with more history".format(unknown))
    return results, stop


# ------------------------------------------------------------------ the whole list

def run_tickets(ledger, cfg, wallet, run_dir, items, batches_per_round=12, max_retries=8, max_dead_rounds=3):
    """Send every item. Returns (sent, skipped, left, stop).

    cfg needs: sender, memo_text, max_fee_drops, batch_max_fee_drops, tag. Each item is a dict with
    address, amount (Decimal), currency, issuer."""
    queue, tries = list(items), {}
    sent = skipped = round_no = dead = 0
    t0 = time.time()

    def single(it, rest):
        """One payment alone. Returns a stop tuple, or None to carry on."""
        nonlocal sent, skipped
        for _ in range(3):
            o, info = send_one(ledger, cfg, wallet, run_dir, it)
            if o != "RETRY":
                break
        sent += o == "OK"
        skipped += o == "SKIP"
        if o in ("STOP", "RETRY"):
            return sent, skipped, [it] + rest, info if o == "STOP" else "{} was not applied after 3 tries".format(it["address"])
        return None

    while queue:
        if len(queue) == 1:     # a Batch needs at least 2 payments
            return single(queue[0], []) or (sent, skipped, [], None)
        take = queue[:batches_per_round * BATCH_MAX]
        groups = [take[i:i + BATCH_MAX] for i in range(0, len(take), BATCH_MAX)]
        if len(groups[-1]) == 1:
            groups[-1].insert(0, groups[-2].pop())
        need = sum(len(g) + 1 for g in groups)      # only what this round uses: the last round reserves fewer
        try:
            tickets = ensure_tickets(ledger, cfg, wallet, need)
        except Exception as e:
            return sent, skipped, queue, L.clean(e, 200)
        round_no += 1
        try:
            results, stop = ticket_wave(ledger, cfg, wallet, run_dir, groups, tickets)
        except Exception as e:
            return sent, skipped, queue, "stopped on an error: {}. Everything offered so far is logged; run " \
                                         "again to settle it".format(L.clean(e, 160))
        if not results and stop:
            return sent, skipped, queue, stop
        queue = queue[len(take):]
        retry, blocked, fails = [], [], {}
        for it, outcome, info in results:
            if outcome == "OK":
                sent += 1
            elif outcome == "SKIP":
                skipped += 1
                fails[info] = fails.get(info, 0) + 1
            elif outcome == "BLOCKED":
                blocked.append(it)
            else:
                key = (it["address"], it["currency"], it["issuer"])
                tries[key] = tries.get(key, 0) + 1
                if tries[key] > max_retries:
                    stop = stop or "{} was not applied after {} tries".format(it["address"], max_retries)
                retry.append(it)
        el = time.time() - t0
        ok_n = sum(1 for _, o, _ in results if o == "OK")
        out(cfg["tag"] + "    round {}: ok {} failed {} retry {} one-by-one {} | sent {} | left {} | {:.0f}s  {:.1f} payments/s".format(
            round_no, ok_n, sum(fails.values()), len(retry), len(blocked), sent, len(queue) + len(retry) + len(blocked),
            el, sent / el if el else 0))
        # Most of a round failing the same way is not bad luck with receivers: something is wrong
        # with the token or the sending wallet (frozen, transfer fee, out of tokens).
        for code, n in fails.items():
            if code in AMBIGUOUS and n >= 4 and n * 2 >= len(results):
                stop = stop or ("{} of {} payments in one round failed with {}. That points at the token or the "
                                "sending wallet, not the receivers. Stopped; those payments are marked failed. "
                                "Fix the cause, then use --retry-failed".format(n, len(results), code))
        if stop:
            return sent, skipped, retry + blocked + queue, stop
        for n, it in enumerate(blocked):    # a group every server refused: one at a time finds the refused wallet
            r = single(it, blocked[n + 1:] + retry + queue)
            if r:
                return r
        queue = retry + queue
        # A round where nothing at all reached the ledger means something is wrong for every payment
        # (jammed network, servers refusing the account). Stop instead of burning retries.
        dead = dead + 1 if results and len(retry) == len(results) else 0
        if dead >= max_dead_rounds:
            return sent, skipped, queue, "{} rounds in a row reached the ledger with nothing applied; stopped. " \
                                         "Nothing is lost: run again when the network settles".format(dead)
    return sent, skipped, [], None
