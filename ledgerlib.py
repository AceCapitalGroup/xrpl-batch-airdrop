"""Shared helpers: the config check, read-only ledger access, the send log, number formatting.

Nothing in this file signs or submits a transaction.
"""
import csv
import json
import os
import re
import sys
import time
from datetime import datetime
from decimal import Decimal, InvalidOperation

from xrpl.clients import JsonRpcClient
from xrpl.core.addresscodec import is_valid_classic_address
from xrpl.models.requests import AccountInfo, AccountLines, AccountObjects, Fee, Ledger as LedgerRequest, ServerInfo, Tx

LOG_FIELDS = ["time", "address", "amount", "status", "result", "tx_hash",
              "last_ledger", "ledger_index", "delivered", "note"]
LOG_STATUS = ("PENDING", "SUCCESS", "FAILED", "NOTAPPLIED")
TF_PARTIAL_PAYMENT = 0x00020000
BUSY = ("tooBusy", "noNetwork", "noCurrent", "noClosed", "slowDown", "notSynced", "notReady")
TX_WINDOW = 100     # ledgers searched back from a transaction's last ledger when proving it never applied
SCAN_MAX = 30          # most ledgers the ledger-by-ledger proof will read per server
LLS_MAX = 50        # so a transaction's last ledger is never set more than this far ahead
CONFIG_KEYS = {"name", "servers", "runs_dir", "signer", "wallets", "tokens", "never_pay", "exclude_file", "memo_text",
               "max_fee_drops", "batch_max_fee_drops", "batches_per_wallet", "ticket_lls_ahead", "release_leftover_tickets"}
TOKEN_KEYS = {"name", "currency", "issuer", "amount", "max_amount"}
LABEL_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
HASH_RE = re.compile(r"^[0-9A-F]{64}$")


def die(msg):
    sys.exit("ERROR: " + msg)


def out(msg):
    print(msg, flush=True)


def clean(s, n=120):
    """Text from a server, made safe to print: no control characters, cut short."""
    return "".join(ch if ch.isprintable() else "?" for ch in str(s))[:n]


def fmt(d):
    """Plain decimal string, no exponent."""
    return format(Decimal(d).normalize(), "f")


def valid_address(a):
    try:
        return isinstance(a, str) and a.startswith("r") and is_valid_classic_address(a)
    except Exception:
        return False


def amount_ok(d):
    """True if d is a token amount the ledger can carry: finite, above zero, at most 15 significant
    digits, and inside the ledger's exponent range."""
    try:
        d = Decimal(d)
    except (InvalidOperation, TypeError, ValueError):
        return False
    if not d.is_finite() or d <= 0:
        return False
    return len(d.normalize().as_tuple().digits) <= 15 and -81 <= d.adjusted() <= 80


def parse_amount(text):
    """A Decimal from user text, or None. Commas are refused: '1,5' and '1,500' cannot be told apart."""
    text = str(text).strip()
    if not re.match(r"^\d+(\.\d+)?$|^\.\d+$", text):
        return None
    d = Decimal(text)
    return d if amount_ok(d) else None


def currency_code(code):
    """The ledger's form of a currency code, or None if it is not valid. Three-character codes are
    case-sensitive; 40-character hex codes are upper-cased."""
    if not isinstance(code, str):
        return None
    if re.match(r"^[0-9A-Fa-f]{40}$", code):
        code = code.upper()
        return None if code.startswith("00") else code
    if re.match(r"^[A-Za-z0-9?!@#$%^&*<>(){}\[\]|]{3}$", code) and code != "XRP":
        return code
    return None


def token_name(code):
    """Readable name of a currency code (40-character hex codes are decoded)."""
    if len(code) == 40:
        try:
            return bytes.fromhex(code).rstrip(b"\0").decode()
        except Exception:
            return code
    return code


# ---------------------------------------------------------------- config

def load_config(path, need_tokens=True):
    """Read and check a config file. Every tool uses this, so a mistake is caught the same way
    everywhere, in one plain line, before anything else happens."""
    if not os.path.isfile(path):
        die("config file not found: {}".format(path))
    try:
        with open(path, encoding="utf-8-sig") as f:
            cfg = json.load(f)
    except ValueError as e:
        die("{} is not valid JSON ({})".format(path, e))
    if not isinstance(cfg, dict):
        die("config must be a JSON object")
    cfg_dir = os.path.dirname(os.path.abspath(path))
    unknown = sorted(k for k in cfg if k not in CONFIG_KEYS and not k.startswith("_"))
    if unknown:
        die("config has a setting this tool does not know: \"{}\". Check the spelling (known: {})".format(
            clean(unknown[0], 40), ", ".join(sorted(CONFIG_KEYS))))

    servers = cfg.get("servers")
    if not isinstance(servers, list) or not servers or not all(isinstance(s, str) for s in servers):
        die("config \"servers\" must be a list of server URLs")
    for s in servers:
        local = re.match(r"^http://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?(/|$)", s)
        if not (s.startswith("https://") or local):
            die("server {} must start with https:// (plain http is allowed only for localhost; "
                "wss:// is not supported, use the JSON-RPC address)".format(clean(s)))

    wallets = cfg.get("wallets")
    if not isinstance(wallets, list) or not wallets:
        die("config \"wallets\" must list at least one sending wallet")
    seen_l, seen_a = set(), set()
    for w in wallets:
        if not isinstance(w, dict) or not isinstance(w.get("label"), str) or not LABEL_RE.match(w["label"]):
            die("every sending wallet needs a \"label\" of letters, digits, - or _ (max 32)")
        if not valid_address(w.get("address")):
            die("wallet {}: \"{}\" is not a valid XRPL address".format(w["label"], clean(w.get("address"))))
        if w["label"].lower() in seen_l or w["address"] in seen_a:
            die("wallet {}: labels (ignoring case) and addresses must not repeat".format(w["label"]))
        seen_l.add(w["label"].lower())
        seen_a.add(w["address"])

    if not cfg.get("signer"):
        cfg["signer"] = wallets[0]["address"]
    if not valid_address(cfg["signer"]):
        die("config \"signer\" is not a valid XRPL address")

    name = cfg.setdefault("name", "drop")
    if not isinstance(name, str) or not LABEL_RE.match(name):
        die("config \"name\" must be letters, digits, - or _ (max 32)")
    if not isinstance(cfg.get("runs_dir"), str) or not cfg["runs_dir"]:
        die("config is missing \"runs_dir\"")
    if not os.path.isabs(cfg["runs_dir"]):      # relative to the config file, wherever you run from
        cfg["runs_dir"] = os.path.join(cfg_dir, cfg["runs_dir"])

    tokens = cfg.get("tokens", [])
    if need_tokens and (not isinstance(tokens, list) or not tokens):
        die("config \"tokens\" must list at least one token")
    names, pairs = set(), set()
    for t in tokens:
        if not isinstance(t, dict) or not isinstance(t.get("name"), str) or not re.match(r"^[A-Za-z0-9 ._$-]{1,20}$", t["name"]):
            die("every token needs a \"name\" (letters, digits, space, . _ $ -, max 20)")
        odd = sorted(k for k in t if k not in TOKEN_KEYS)
        if odd:
            die("token {}: unknown setting \"{}\" (known: {})".format(t["name"], clean(odd[0], 40), ", ".join(sorted(TOKEN_KEYS))))
        code = currency_code(t.get("currency"))
        if code is None:
            die("token {}: \"{}\" is not a valid currency code. Use 3 characters (case matters), or the "
                "40-character hex code for longer names".format(t["name"], clean(t.get("currency"))))
        t["currency"] = code
        if not valid_address(t.get("issuer")):
            die("token {}: the issuer is not a valid XRPL address".format(t["name"]))
        if t["issuer"] in seen_a:
            die("token {}: the issuer cannot be one of the sending wallets. Send from a wallet that holds "
                "the token".format(t["name"]))
        if t["name"] in names or (code, t["issuer"]) in pairs:
            die("token {}: each token may be listed once (names and currency/issuer pairs must not repeat)".format(t["name"]))
        names.add(t["name"])
        pairs.add((code, t["issuer"]))
        amt = t.get("amount")
        if str(amt).lower() == "auto":
            t["amount"] = "auto"
            if "max_amount" in t and parse_amount(t["max_amount"]) is None:
                die("token {}: \"max_amount\" is not a valid amount".format(t["name"]))
        elif "amount" in t and parse_amount(amt) is None:
            die("token {}: \"amount\" must be \"auto\" or a number above zero with at most 15 digits, "
                "written without commas".format(t["name"]))

    never = cfg.setdefault("never_pay", [])
    if not isinstance(never, list) or not all(valid_address(a) for a in never):
        die("config \"never_pay\" must be a list of valid XRPL addresses")
    ex = cfg.get("exclude_file") or ""
    if ex:
        ex = ex if os.path.isabs(ex) else os.path.join(cfg_dir, ex)
        if not os.path.isfile(ex):
            die("exclude_file not found: {}".format(ex))
    cfg["exclude_file"] = ex

    memo = cfg.setdefault("memo_text", "")
    if not isinstance(memo, str) or len(memo.encode()) > 512:
        die("config \"memo_text\" must be text of at most 512 bytes")
    for k, lo, hi, default in (("max_fee_drops", 10, 1000000, None), ("batch_max_fee_drops", 100, 10000000, None),
                               ("batches_per_wallet", 1, 27, 12), ("ticket_lls_ahead", 4, LLS_MAX, 8)):
        v = cfg.get(k, default)
        if isinstance(v, bool) or not isinstance(v, int) or not (lo <= v <= hi):
            die("config \"{}\" must be a whole number from {} to {}".format(k, lo, hi))
        cfg[k] = v
    cfg["_dir"] = cfg_dir
    return cfg


def read_exclude(cfg):
    """Every address that must never be paid: never_pay, the exclude file, and the sending wallets."""
    never = set(cfg["never_pay"]) | {w["address"] for w in cfg["wallets"]}
    if cfg["exclude_file"]:
        with open(cfg["exclude_file"], encoding="utf-8-sig") as f:
            for n, line in enumerate(f, 1):
                parts = [x.strip().strip("\"'") for x in line.split("#")[0].split(",")]
                a = parts[0]
                if not a or (n == 1 and a.lower() == "address"):
                    continue
                if any(valid_address(x) for x in parts[1:]):
                    die("{} line {}: more than one address on a line. Put one address per line.".format(cfg["exclude_file"], n))
                if not valid_address(a):
                    die("{} line {}: \"{}\" is not a valid XRPL address".format(cfg["exclude_file"], n, clean(a, 40)))
                never.add(a)
    return never


# ---------------------------------------------------------------- send log

def log_path(run_dir):
    return os.path.join(run_dir, "send_log.csv")


def read_log(run_dir):
    """Every row of a send log. A damaged log stops the tool: a row that cannot be read might be a
    payment that was made, and guessing could pay someone twice."""
    path = log_path(run_dir)
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        return []
    with open(path, newline="", encoding="utf-8") as f:
        raw = f.read()
    if not raw.endswith("\n"):
        die("{} ends in the middle of a line (the last write was cut short). Open it, check that last "
            "payment on a ledger explorer, complete or remove the line, then run again.".format(path))
    rows = list(csv.reader(raw.splitlines()))
    if rows[0] != LOG_FIELDS:
        die("{} does not start with the expected header line. It may be damaged; do not send from this "
            "run folder until it is repaired.".format(path))
    got = []
    for n, r in enumerate(rows[1:], 2):
        if len(r) != len(LOG_FIELDS):
            die("{} line {} is damaged ({} fields, expected {}). Repair it before running again.".format(
                path, n, len(r), len(LOG_FIELDS)))
        d = dict(zip(LOG_FIELDS, (v.strip() for v in r)))
        if d["status"] not in LOG_STATUS or not HASH_RE.match(d["tx_hash"]) or not valid_address(d["address"]):
            die("{} line {} is not a valid log row. Repair it before running again.".format(path, n))
        got.append(d)
    return got


def start_log(run_dir):
    """Create the log (header only) if it is not there yet: the mark that a live run has started in
    this folder, written before the run reserves any Ticket."""
    path = log_path(run_dir)
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, "a", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(LOG_FIELDS)
            _sync(f)


def _sync(f):
    f.flush()
    os.fsync(f.fileno())
    if sys.platform == "darwin":    # on macOS only this pushes the drive's own cache to disk
        try:
            import fcntl
            fcntl.fcntl(f.fileno(), fcntl.F_FULLFSYNC)
        except OSError:
            pass


def append_log(run_dir, row):
    """Append one line and force it to disk at once, so a crash cannot lose it."""
    path = log_path(run_dir)
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(fd, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=LOG_FIELDS, extrasaction="ignore")
        if os.fstat(f.fileno()).st_size == 0:
            w.writeheader()
        row = dict(row)
        if not row.get("time"):
            row["time"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        w.writerow(row)
        _sync(f)


# ---------------------------------------------------------------- ledger (read-only)

class Ledger:
    """JSON-RPC access that moves to the next server when one is busy or down."""

    def __init__(self, servers):
        self.servers = list(servers)
        self.clients = [JsonRpcClient(s) for s in self.servers]
        self.i = 0

    @property
    def client(self):
        return self.clients[self.i]

    def next_server(self):
        self.i = (self.i + 1) % len(self.clients)

    def request(self, req, allow_errors=(), client=None):
        """The result of a request. Raises unless the server answered without an error, or with one
        of `allow_errors`. With `client`, asks that one server only."""
        last_err = None
        for _ in range(1 if client else len(self.clients) * 2):
            c = client or self.clients[self.i]
            try:
                resp = c.request(req)
                err = None if resp.is_successful() else resp.result.get("error", "unknown error")
                if err is None or err in allow_errors:
                    return resp.result
                if err not in BUSY:
                    raise LedgerError(clean(err))
                last_err = err
            except LedgerError:
                raise
            except Exception as e:      # network trouble: try the next server
                last_err = type(e).__name__
            if not client:
                self.next_server()
                time.sleep(1)
        raise RuntimeError("no server answered ({})".format(clean(last_err)))

    def validated_ledger(self):
        return self.request(ServerInfo())["info"]["validated_ledger"]

    def reserves(self):
        """(account reserve, reserve per owned object) in XRP, as the network sets them now."""
        v = self.validated_ledger()
        return float(v["reserve_base_xrp"]), float(v["reserve_inc_xrp"])

    def fees(self):
        """(base fee, fee to get into the open ledger right now) in drops, for a plain transaction."""
        d = self.request(Fee())["drops"]
        return int(d["base_fee"]), int(d["open_ledger_fee"])

    def account_info(self, address, ledger_index="validated"):
        r = self.request(AccountInfo(account=address, ledger_index=ledger_index), allow_errors=("actNotFound",))
        if r.get("error") == "actNotFound":
            return None
        return r

    def lines(self, account):
        """Every trust line of an account. Always follows the marker: a page can be empty and still
        carry one."""
        lines, marker = [], None
        while True:
            r = self.request(AccountLines(account=account, ledger_index="validated", limit=400, marker=marker))
            lines += r["lines"]
            marker = r.get("marker")
            if not marker:
                return lines

    def tickets(self, account):
        tk, marker = [], None
        while True:
            r = self.request(AccountObjects(account=account, type="ticket", ledger_index="validated",
                                            limit=400, marker=marker))
            tk += [int(o["TicketSequence"]) for o in r["account_objects"]]
            marker = r.get("marker")
            if not marker:
                return sorted(tk)

    def _absent_by_scan(self, client, tx_hash, lo, hi):
        """True only if this server shows every ledger from lo to hi as validated and none of them
        holds the transaction. Needed because a server answers "searched_all: false" for a range
        that contains an empty ledger (common on testnet), even when it has every ledger."""
        if hi - lo > SCAN_MAX:
            return False
        want = str(tx_hash).upper()
        try:
            for seq in range(lo, hi + 1):
                r = self.request(LedgerRequest(ledger_index=seq, transactions=True, expand=False), client=client)
                led = r.get("ledger") or {}
                if r.get("validated") is not True or int(led.get("ledger_index", -1)) != seq:
                    return False
                txs = led.get("transactions")
                if not isinstance(txs, list) or any(not isinstance(t, str) for t in txs):
                    return False
                if want in (t.upper() for t in txs):
                    return False
            return True
        except Exception:
            return False

    def find_tx(self, tx_hash, last_ledger, first_ledger=None):
        """Look a transaction up on every server. Returns (fields, proven_absent).

        fields: the validated result if any server has it, else None.
        proven_absent: True only if EVERY server that answered says it searched every ledger the
        transaction could be in (from the ledger it was signed in, when the log has it, else the
        TX_WINDOW ledgers up to its last ledger) and it is not there,
        and at least two answered when two or more are configured. A plain "not found" proves
        nothing: that server may be behind, or may have dropped those ledgers."""
        lls = int(last_ledger)
        lo = max(1, lls - TX_WINDOW)
        if first_ledger and 0 <= lls - int(first_ledger) <= TX_WINDOW:
            lo = max(1, int(first_ledger) - 1)      # only the ledgers it could really be in
        found, absent, vague = [], 0, 0
        for c in self.clients:
            try:
                r = self.request(Tx(transaction=tx_hash, min_ledger=lo, max_ledger=int(last_ledger)),
                                 allow_errors=("txnNotFound",), client=c)
            except Exception:
                continue
            if r.get("error") == "txnNotFound":
                if r.get("searched_all") is True or self._absent_by_scan(c, tx_hash, lo, lls):
                    absent += 1
                else:
                    vague += 1
                continue
            f = tx_fields(r)
            if f["validated"] and final_result(f["result"]):
                found.append(f)
            else:
                vague += 1      # seen but not validated, or an answer without a usable result
        # The servers must agree. One server alone cannot settle a payment when others say
        # something different: a wrong "it failed" or "it is not there" would lead to paying twice.
        if found:
            same = all((f["result"], str(f["ledger_index"])) == (found[0]["result"], str(found[0]["ledger_index"])) for f in found)
            return (found[0], False) if same and not absent else (None, False)
        need = min(2, len(self.clients))
        return None, (absent >= need and vague == 0)


def final_result(code):
    """True for a result that is final once validated: success, or a 'tec' failure that claimed a
    fee. Anything else in a "validated" answer is not a real ledger outcome and settles nothing."""
    return isinstance(code, str) and (code == "tesSUCCESS" or code.startswith("tec"))


class LedgerError(RuntimeError):
    """A server answered with a real error (not 'busy')."""


def tx_fields(result):
    """The same fields from API v1 and v2 tx answers."""
    tx = result.get("tx_json", result)
    meta = result.get("meta", {}) or {}
    return {
        "validated": bool(result.get("validated")),
        "result": meta.get("TransactionResult"),
        "delivered": meta.get("delivered_amount"),
        "ledger_index": result.get("ledger_index", tx.get("ledger_index")),
    }


def wait_for_result(ledger, tx_hash, last_ledger, timeout=180, poll=2, first_ledger=None):
    """Wait until a transaction is in a validated ledger, or is proven never to have applied.
    Returns (status, fields): SUCCESS, FAILED, EXPIRED (proven absent: it can never apply) or
    PENDING (not known yet; never treat this as "did not happen")."""
    t0 = time.time()
    while True:
        try:
            f, absent = ledger.find_tx(tx_hash, last_ledger, first_ledger)
            if f is not None:
                return ("SUCCESS" if f["result"] == "tesSUCCESS" else "FAILED"), f
            if absent:
                return "EXPIRED", {}
        except Exception as e:      # a busy server must never crash a run that has payments in flight
            out("    (server trouble while checking: {}; retrying)".format(clean(e, 80)))
            time.sleep(6)
        if time.time() - t0 >= timeout:
            return "PENDING", {}
        time.sleep(poll)
