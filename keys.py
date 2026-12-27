"""Read a wallet secret at a hidden prompt. The secret stays in memory only: it is never printed,
logged, or written to disk, and it is never read from a file, an argument, or the environment.
"""
import os
import re
import sys
import time

SEED_RE = r"^s[1-9A-HJ-NP-Za-km-z]{20,40}$"
SIX = r"(?<!\d)\d{6}(?!\d)"


def read_hidden_paste(prompt, settle=1.5):
    """Read a secret with echo off, taking a multi-line paste in one go.

    Echo is switched off BEFORE the prompt is shown, and anything typed or pasted before that moment
    is thrown away, so an early paste is never shown and never used. Lines are then read until a
    seed or 8 six-digit numbers have arrived. If something else arrives, echo stays off until the
    input has been quiet for a while, so the rest of a bad paste cannot land on screen or in the
    shell."""
    try:
        import select
        import termios
    except ImportError:
        sys.exit("The hidden key prompt needs a Unix terminal. On Windows, run this tool inside WSL.")
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    new = termios.tcgetattr(fd)
    new[3] &= ~termios.ECHO
    chunks = []
    try:
        termios.tcsetattr(fd, termios.TCSAFLUSH, new)      # echo off, and drop anything already typed
        sys.stdout.write(prompt)
        sys.stdout.flush()
        chunks.append(os.read(fd, 65536))
        while True:
            text = b"".join(chunks).decode("utf-8", "ignore")
            if len(re.findall(SIX, text)) >= 8 or re.match(r"^\s*" + SEED_RE[1:-1] + r"\s*$", text):
                break
            # digits so far: the rest of a multi-row paste may still be coming, so wait longer
            r, _, _ = select.select([fd], [], [], 60 if re.search(r"\d", text) and not re.search(r"[A-Za-z]", text) else settle)
            if not r:
                break
            data = os.read(fd, 65536)
            if not data:
                break
            chunks.append(data)
        while select.select([fd], [], [], 0.5)[0]:          # swallow whatever is still arriving
            if not os.read(fd, 65536):
                break
        termios.tcflush(fd, termios.TCIFLUSH)
    finally:
        termios.tcsetattr(fd, termios.TCSANOW, old)
        sys.stdout.write("\n")
        sys.stdout.flush()
    return b"".join(chunks).decode("utf-8", "ignore").replace("\r", "\n")


def load_wallet(address, regular_key=None, master_disabled=False):
    """Ask for the secret that signs for `address`: its own, or its regular key's. Exits if the
    secret belongs to any other account. Accepts a family seed or 8 x 6 secret numbers."""
    from xrpl import CryptoAlgorithm
    from xrpl.wallet import Wallet

    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        sys.exit("A live run must be started by a person in a real terminal window.")
    print("\nEnter the secret that signs for {}.".format(address))
    print("Typing is hidden and nothing is saved. Family seed (starts with 's') or 8 six-digit secret numbers.")
    print("Wait for the word Secret before you paste; anything pasted earlier is thrown away.")
    secret = read_hidden_paste("Secret: ")
    if not secret.strip():
        sys.exit("No secret entered. Nothing sent.")
    try:
        if re.match(SEED_RE, secret.strip()):
            s = secret.strip()
            # xrpl-py assumes ed25519. Seeds that start 'sEd' are ed25519; every other seed is
            # secp256k1. The wrong choice derives the wrong address.
            alg = CryptoAlgorithm.ED25519 if s.startswith("sEd") else CryptoAlgorithm.SECP256K1
            derive = lambda master: Wallet.from_seed(s, algorithm=alg, master_address=master)
        else:
            groups = re.findall(SIX, secret)
            digits = re.sub(r"\D", "", secret)
            if len(groups) != 8:
                if len(digits) == 48 and not groups:
                    groups = [digits[i:i + 6] for i in range(0, 48, 6)]
                else:
                    sys.exit("That is not a seed and not 8 six-digit numbers. Nothing sent.")
            derive = lambda master: Wallet.from_secret_numbers(groups, master_address=master)
        w = derive(None)
        if w.classic_address != address:
            if regular_key and w.classic_address == regular_key:
                w = derive(address)
                print("Signing for {} with its regular key {}".format(address, regular_key))
            else:
                sys.exit("That secret belongs to {}, not {} or its regular key. Nothing sent.".format(
                    w.classic_address, address))
        elif master_disabled:
            sys.exit("The master key of {} is disabled; enter its regular key's secret. Nothing sent.".format(address))
    except SystemExit:
        raise
    except Exception as e:
        sys.exit("Could not read that secret ({}). Nothing sent.".format(type(e).__name__))
    finally:
        secret = None
    return w


def signer_for(wallet, address):
    """The same key pair, signing for another account that names it as its regular key."""
    from xrpl.wallet import Wallet
    if wallet.classic_address == address:
        return wallet
    return Wallet(wallet.public_key, wallet.private_key, master_address=address)


def key_address(wallet):
    """The address of the key pair itself (differs from wallet.classic_address when the key is a
    regular key signing for another account)."""
    from xrpl.core.keypairs import derive_classic_address
    return derive_classic_address(wallet.public_key)
