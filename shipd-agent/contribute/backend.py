# Which way contributor mode drives Shipd: the challenge page in a headless
# browser (default; every tier) or the official Shipd CLI (higher tiers).
#
# Chosen once in the contributor setup (`./run.sh --mode contributor` asks on
# its first run and saves SHIPD_BACKEND to .env); --backend overrides it.

from __future__ import annotations

import argparse
import getpass
import imaplib
import os
import sys
from pathlib import Path

from auth import DEFAULT_IMAP_HOST, DEFAULT_IMAP_PORT, IMAP_PASSWORD_KEY, REPO_ROOT, stored_imap_password

BACKENDS = ("browser", "cli")
DEFAULT_BACKEND = "browser"
ENV_KEY = "SHIPD_BACKEND"

QUESTION = """\
How should the contributor agent work on Shipd?
  1) Browser   — fills the challenge page in a headless Chromium (every tier)
  2) Shipd CLI — the official `shipd` CLI (needs a tier with CLI access)
Choose 1 or 2 [1]: """


def normalize_backend(raw: str | None) -> str | None:
    value = (raw or "").strip().lower()
    if value in {"1", "browser", "web", "page", "playwright"}:
        return "browser"
    if value in {"2", "cli", "shipd", "shipd-cli"}:
        return "cli"
    return None


def configured_backend() -> str | None:
    return normalize_backend(os.getenv(ENV_KEY))


def chosen_backend(override: str | None = None) -> str:
    return normalize_backend(override) or configured_backend() or DEFAULT_BACKEND


def make_shipd(quest: str, backend: str | None = None, *, headed: bool = False, log=None, on_github_needed=None):
    """The Shipd driver for ``backend`` (default: the configured one)."""
    if chosen_backend(backend) == "cli":
        from contribute.shipd_cli import ShipdCli

        return ShipdCli(quest=quest)
    from contribute.shipd_browser import ShipdBrowser

    return ShipdBrowser(quest=quest, headless=False if headed else None, log=log,
                        on_github_needed=on_github_needed)


def save_env(env_file: Path, key: str, value: str) -> None:
    from dotenv import set_key

    env_file.parent.mkdir(parents=True, exist_ok=True)
    env_file.touch(exist_ok=True)
    set_key(str(env_file), key, value, quote_mode="never")
    os.environ[key] = value


def save_backend(env_file: Path, backend: str) -> None:
    save_env(env_file, ENV_KEY, backend)


# --- Shipd sign-in (browser backend and reviewer mode) --------------------------

SIGN_IN_INTRO = """Shipd signs you in with a code it emails you. With an app password for that
mailbox (IMAP), the agent reads the code itself and signs in headlessly; without
one you type the code in a browser window once (./run.sh --mode contributor login)."""


# Set to "manual" when the person skips the question: asked once, not every run.
SIGN_IN_CHOICE_KEY = "SHIPD_SIGN_IN"


def sign_in_settings(env_file: Path) -> tuple[str, bool]:
    """(AUTH_EMAIL, whether a mailbox password is available)."""
    from dotenv import dotenv_values

    saved = dotenv_values(env_file) if env_file.exists() else {}
    email = (os.getenv("AUTH_EMAIL") or saved.get("AUTH_EMAIL") or "").strip()
    password = bool((os.getenv("AUTH_PASSWORD") or saved.get("AUTH_PASSWORD") or "").strip() or stored_imap_password())
    return email, password


def sign_in_skipped(env_file: Path) -> bool:
    from dotenv import dotenv_values

    saved = dotenv_values(env_file) if env_file.exists() else {}
    return (os.getenv(SIGN_IN_CHOICE_KEY) or saved.get(SIGN_IN_CHOICE_KEY) or "").strip().lower() == "manual"


def _skip_sign_in(env_file: Path, message: str) -> None:
    save_env(env_file, SIGN_IN_CHOICE_KEY, "manual")
    print(f"{message} Sign in once later: ./run.sh --mode contributor login "
          f"(remove {SIGN_IN_CHOICE_KEY} from .env to be asked again).")


def imap_login_error(email: str, password: str, host: str, port: int = DEFAULT_IMAP_PORT) -> str:
    """Why the mailbox refuses this password ("" when it signs in)."""
    try:
        with imaplib.IMAP4_SSL(host, port, timeout=20) as client:
            client.login(email, password)
            client.logout()
    except (imaplib.IMAP4.error, OSError) as exc:
        return str(exc) or type(exc).__name__
    return ""


def ask_sign_in(env_file: Path, *, read=input, secret=getpass.getpass, check=imap_login_error) -> bool:
    """Ask for the Shipd sign-in email and its mailbox app password once.

    The email (and a non-Gmail IMAP host) go to .env; the password goes to the
    OS keychain like the LLM key, never to .env. Returns True when anything was
    saved. Enter skips: sign in by hand with `login` instead."""
    email, has_password = sign_in_settings(env_file)
    if (email and has_password) or sign_in_skipped(env_file):
        return False
    print(SIGN_IN_INTRO)
    saved = False
    if not email:
        email = read("Shipd sign-in email (Enter to skip): ").strip()
        if "@" not in email:
            _skip_sign_in(env_file, "Skipped.")
            return True
        save_env(env_file, "AUTH_EMAIL", email)
        saved = True
    domain = email.rsplit("@", 1)[-1].lower()
    gmail = domain in ("gmail.com", "googlemail.com")
    from dotenv import dotenv_values

    host = (os.getenv("IMAP_HOST") or (dotenv_values(env_file) if env_file.exists() else {}).get("IMAP_HOST") or "")
    if not host:
        host = DEFAULT_IMAP_HOST if gmail else (read(f"IMAP server for {domain} [imap.{domain}]: ").strip()
                                                or f"imap.{domain}")
        if host != DEFAULT_IMAP_HOST:
            save_env(env_file, "IMAP_HOST", host)
    where = " (Google Account > Security > 2-Step Verification > App passwords)" if gmail else ""
    for attempt in range(2):
        # App passwords are shown in groups of four; the spaces are not part of it.
        password = "".join(secret(f"IMAP app password for {email}{where}, hidden (Enter to skip): ").split())
        if not password:
            _skip_sign_in(env_file, "Skipped.")
            return True
        problem = check(email, password, host)
        if not problem:
            break
        print(f"The mailbox refused it ({problem}).")
        if attempt:
            _skip_sign_in(env_file, "Not saved.")
            return True
    from review.credentials import CredentialStoreError, store_key

    try:
        stored = store_key(IMAP_PASSWORD_KEY, password, min_length=8)
    except CredentialStoreError as exc:
        print(f"Could not save the app password ({exc}); set AUTH_PASSWORD in .env instead.")
        return saved
    print(f"Saved the app password to {stored} (not to .env); Shipd sign-in is headless from now on.")
    return True


def ask_backend(env_file: Path, *, read=input) -> str:
    """Ask once and save the answer; Enter keeps the browser."""
    try:
        answer = read(QUESTION)
    except EOFError:
        answer = ""
    backend = normalize_backend(answer) or DEFAULT_BACKEND
    save_backend(env_file, backend)
    print(f"Saved {ENV_KEY}={backend} to {env_file}. Change it later with --backend or in .env.")
    return backend


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Choose how contributor mode drives Shipd.")
    parser.add_argument("--env-file", default=str(REPO_ROOT / ".env"))
    parser.add_argument("--set", choices=BACKENDS, help="Save this choice without asking")
    parser.add_argument("--if-unset", action="store_true", help="Ask only when SHIPD_BACKEND is not set")
    parser.add_argument("--sign-in-if-unset", action="store_true",
                        help="Ask for the Shipd sign-in email and mailbox app password when they are not set")
    args = parser.parse_args(argv)
    env_file = Path(args.env_file).expanduser()
    if args.sign_in_if_unset:
        if sys.stdin.isatty():
            ask_sign_in(env_file)
        return 0
    if args.set:
        save_backend(env_file, args.set)
        return 0
    if args.if_unset:
        from dotenv import dotenv_values

        if configured_backend() or normalize_backend((dotenv_values(env_file) if env_file.exists() else {}).get(ENV_KEY)):
            return 0
    if not sys.stdin.isatty():
        return 0
    ask_backend(env_file)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
