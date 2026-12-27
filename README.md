# xrpl-batch-airdrop

Send a very large token airdrop on the XRP Ledger in hours instead of days, from your own computer,
with one key entry.

It uses two ledger features together:

- **Batch (XLS-56)**: up to 8 payments under one signature.
- **Tickets**: reserved sequence numbers that can be used in any order, so many Batches from one
  wallet can land in the same ledger instead of waiting in line.

Several sending wallets can run side by side, all signed by one key.

**Status: early release.** This is a cleaned-up public version of a private tool that ran a real
mainnet drop (below). The public version has been tested on the XRPL testnet only. Read the code
before you trust it with funds, run the tests, and do a small real send before a big one.

## What it has done

One mainnet run of the private tool this came from: **72,012 payments of nine tokens in 1 hour 55
minutes** (about 10 payments a second) from three wallets signed by one key, started with one
command. Network fees for the run were about 6.5 XRP.

## What it does

| Feature | How |
|---|---|
| Speed | Each wallet offers a round of Batches (default 12, up to 27) to the network at once, each on its own Ticket |
| One key | Helper wallets name the signer wallet as their regular key; the secret is typed once |
| Bulk pre-flight | One pass over the issuer's trust lines leaves out full and frozen lines before anything is sent |
| Never pays twice | See "How it avoids paying twice" below |
| Stop and resume | Ctrl+C or a crash: the same command on the same folder carries on |
| Fee caps | It never signs a fee above the caps in your config, whatever a server says |
| Many tokens | One run can send several tokens; payments are dealt evenly across the sending wallets |
| Clean finish | Tickets that were not used are released at the end, so their XRP reserve comes back |
| Exact amounts | Direct payments only: no partial payments, no paths. The delivered amount is checked on the ledger |

## What it does not do

- **Tokens with a transfer fee** are refused. A direct payment of an exact amount cannot carry one.
- **XRP airdrops.** Tokens only.
- **Windows** without WSL. The hidden key prompt needs a Unix terminal (macOS, Linux, WSL).
- **Decide who deserves a drop.** In trust-line mode it pays *every* wallet with a trust line for the
  token: holders with zero balance, exchanges and pool accounts included. Leaving wallets out is
  your job (`never_pay`, `exclude_file`, or your own `--list`).

## Step by step

### 1. Install

```bash
git clone <this repo> && cd xrpl-batch-airdrop
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

Python 3.9 or newer.

### 2. Run the tests

```bash
python tests/test_offline.py
```

No network, nothing sent. It builds the situations that could lose money (a server that is behind,
a lying fee, a damaged log, two copies running, bad input) and checks the tool refuses or waits.

```bash
python tests/testnet_demo.py
```

The whole flow on the XRPL testnet with throwaway faucet wallets. It checks every receiving wallet
on the ledger and runs the drop a second time to show nobody is paid twice. Takes a few minutes.

### 3. Write your config

```bash
cp config.example.json config.json
```

Fill in your servers, sending wallets and tokens (table below). `config.json` is ignored by git.
**Only ever use a config you wrote yourself.** The config decides which key controls your helper
wallets and where tokens go.

### 4. Fund the sending wallets with XRP

Per wallet, at the default speed of 12 Batches a round, have about **25 XRP spare** above the
wallet's reserve: up to 21.6 XRP is held by Tickets while it runs (it comes back), the rest is for
fees. Each trust line the wallet needs also reserves XRP. The dry run tells you if a wallet is short.

### 5. Set up each sending wallet

Dry run first (shows what would change, signs nothing):

```bash
python setup_wallet.py config.json rYOURWALLET
```

Then for real. It asks for **that wallet's own secret**:

```bash
python setup_wallet.py config.json rYOURWALLET --live
```

Do this once for every sending wallet, the signer included. It adds trust lines for the tokens. For
helper wallets it also sets the signer wallet as the regular key.

> **That gives the signer's key full control of the helper wallet.** It can spend everything in it.
> Use helper wallets made for drops, with a signer wallet you own, and take the key off afterwards
> (step 11). The tool will not replace a different regular key that is already there unless you add
> `--replace-key`, and will not touch a wallet whose master key is disabled.

Then send each sending wallet the tokens it will hand out. With several wallets, each needs its
share of every token (an even split works).

### 6. Build the list

Reads the ledger. Sends nothing.

```bash
python build.py config.json
```

pays every trust line of every token in the config. Or pay your own list:

```bash
python build.py config.json --list mylist.csv
```

`mylist.csv` is comma-separated with a header line: `address,amount,token` (`token` is a token
`name` from your config, and may be left out when the config has one token). Amounts use a dot for
decimals and **no commas**.

Add `--check-accounts` to also look up every receiving account and leave out the ones that need a
destination tag or only accept authorised deposits. Slower, one lookup per wallet.

The build prints the run folder and the exact next command. Open `not_paid.csv` in that folder to
see who was left out and why.

**Build once per drop.** The record of who was paid lives in the run folder. A new build knows
nothing about payments already made from an earlier one, so the tool refuses to rebuild a drop that
has started unless you add `--again`.

### 7. Dry run

```bash
python drop.py config.json <run folder>
```

Checks every server is on the same network, that Batch is switched on there, the tokens (issuer,
freeze, transfer fee), each wallet's balance, spare XRP, regular key and frozen lines. It prints
each token's issuer, payment count, total and largest single payment. Read that summary.

### 8. Small real send first

Before a big drop, send to two or three of your own wallets with `--list`, using a different
`name` in the config. Check they arrived as you expect in a wallet app.

### 9. Send

```bash
python drop.py config.json <run folder> --live
```

It shows the same summary, asks for the signer's secret at a hidden prompt (wait for the word
`Secret` before you paste), then for the word `SEND`.

### 10. Check, and carry on if it stopped

Each wallet's folder has `send_log.csv`. Every payment has a row with its transaction ID; the last
row for an ID is its outcome:

| Status | Meaning |
|---|---|
| `SUCCESS` | Paid. On the ledger |
| `FAILED` | On the ledger, not paid; the `result` column says why |
| `NOTAPPLIED` | Proven never to have reached the ledger. It is sent again |
| `PENDING` | Offered, outcome not known yet. The next run settles it before sending anything |

If a run stopped for any reason, run **the same command on the same folder**. It first settles
anything unknown, then pays only who is left.

Failures and what happens next:

- Refused by the receiving wallet (`tecNO_LINE`, `tecNO_PERMISSION`, `tecDST_TAG_NEEDED`,
  `tecNO_DST`, `tecNO_AUTH`): final, not tried again.
- `tecPATH_DRY`, `tecPATH_PARTIAL`, `tecFROZEN`: usually the receiver closed or filled the line
  after the list was built. Skipped. If most of a round fails this way the run stops, because that
  points at the token or the sending wallet. Fix the cause, then add `--retry-failed`.
- Anything else (for example the sending wallet ran out of tokens): the run stops, and those
  payments are tried again on the next run.

After a power cut or a hard shutdown, check the last few lines of each `send_log.csv` against a
ledger explorer before you carry on: the log is forced to disk after every line, but no program can
fully promise what a drive does when the power goes.

Never delete or edit `send_log.csv` while a drop is unfinished. If it is damaged (a crash mid-write)
the tool stops and tells you which line, rather than guess.

### 11. When you are done

If a run was stopped and will not be carried on, give back the XRP its Tickets hold:

```bash
python free_tickets.py config.json rWALLET --live
```

Take the regular key off each helper wallet (asks for the helper's own secret):

```bash
python setup_wallet.py config.json rHELPER --remove-key --live
```

## How it avoids paying twice

1. Every payment is written to the log with its own transaction ID and expiry ledger **before** it
   is offered to the network, and the write is forced to disk.
2. A payment is sent again only after the servers have **proven** it never applied: every server
   that answers must say it searched every ledger the payment could have been in and it is not
   there (or, when a server cannot say so, the tool reads each of those ledgers from it and finds
   them all validated and without the payment), and with two or more servers in the config at
   least two must answer. "Not found" alone is
   never enough, because a server can be behind or can have dropped old ledgers. If servers
   disagree about a payment, it is treated as unknown.
3. Until there is proof either way the payment stays `PENDING`, counts as paid, and the run stops
   and says so. If that keeps happening, add a server that keeps more history.
4. One live run per folder: a second copy started on the same folder is refused. A second run
   folder for a drop of the same name is refused too, at build time and again at send time.
5. The list is checked again at send time: bad addresses, bad amounts, duplicates and never-pay
   addresses stop the run before anything is signed.

What it cannot protect you from: overriding those refusals (`--again`, `--separate-drop`, a changed
`name`, or a moved run folder), deleting the log, using the same sending wallet for something else
while a run is live, or servers that all lie to you in the same way. List at least two servers run
by different operators.

## The config

| Key | Meaning |
|---|---|
| `name` | Short name of this drop (letters, digits, `-`, `_`). Goes into the run folder's name |
| `servers` | JSON-RPC servers (`https://`). Use at least two; the tool moves on when one is busy. All must be the same network |
| `runs_dir` | Where run folders go. Relative paths are relative to the config file |
| `signer` | The wallet whose secret you will type. Default: the first sending wallet |
| `wallets` | Sending wallets: a short `label` and the `address` of each |
| `tokens` | For each token: `name`, `currency`, `issuer`, `amount` |
| `currency` | 3 characters exactly as on the ledger (capital and small letters matter), or the 40-character hex code for longer names |
| `amount` | A fixed number per receiving wallet, or `"auto"` to split what the sending wallets hold evenly. With `"auto"` you can add `"max_amount"` as a ceiling. Not needed with `--list` |
| `never_pay` | List of addresses that are never paid |
| `exclude_file` | Text file, one address per line, never paid. `#` starts a comment |
| `memo_text` | Memo on every payment. Leave empty for none |
| `batch_max_fee_drops` | Most it will pay for one Batch. A Batch of 8 costs 10 times the network's current price for one transaction |
| `max_fee_drops` | Most it will pay for a single transaction (reserving Tickets, one-off payments) |
| `batches_per_wallet` | Batches each wallet offers per round, 1 to 27. 12 is a steady choice for a long unattended run |

A typo in any address, including in `never_pay` and `exclude_file`, is an error, not a silent skip.

## Fees and XRP

- **Tickets.** Each Ticket reserves XRP (0.2 at the time of writing; the tool reads the real figure
  from the network) until it is used. 12 Batches a round holds up to 108 Tickets, about 21.6 XRP per
  wallet, and it comes back as the Tickets are used.
- **Fees.** A Batch of 8 payments costs 10 times the price of one plain transaction. On a quiet
  network that is 100 drops, about 12 drops a payment. Budget 100 drops a payment for a network
  with some traffic.
- **Busy network.** A Batch cannot wait in the servers' queue; it pays the going price or it does
  not go. The tool pays the going price up to `batch_max_fee_drops` and never more. When the going
  price is above the cap it offers the cap anyway: the Batch gets in when a ledger has room, and if
  it does not, no fee is charged and it is sent again a few ledgers later. So a busy network makes
  a run slower, not more expensive than the cap. If several rounds in a row land nothing, the run
  stops; run it again later or raise the cap.

## Your keys

The secret is read at a hidden prompt and kept in memory only. It is not written to disk, logged,
or taken from a file, a command-line argument or an environment variable. Echo is switched off
before the prompt appears, and anything pasted before that is thrown away. There is no server and
no account: the tool talks to the XRPL servers you list and to nothing else.

The servers you list can see what you send and can lie about the ledger. No server can make the
tool sign a fee above your caps. With two or more servers listed, one wrong server alone cannot
make it pay twice: the servers must agree before a payment is settled, and when they do not, the
tool stops. With a single server you are trusting that server completely. A lying server can still
feed a false list of trust lines to `build.py`, which is why the send shows each token's issuer,
count, total and largest payment before you type `SEND`. Use servers you trust.

## Use it responsibly

Sending tokens to wallets that did not ask for them can be treated as spam by wallets, explorers and
server operators, and can get an account flagged. Send to people who hold your token or opted in,
keep the memo honest, and follow the law where you are. Public servers are a shared resource; for
very large runs, use your own server or a paid endpoint.

## No warranty

This software is provided as is, under the MIT licence. Payments on the XRP Ledger cannot be undone.
You are responsible for every transaction you sign.
