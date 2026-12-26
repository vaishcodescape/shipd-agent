"""Interactive configuration for reviewer sign-in."""

from __future__ import annotations

import argparse
import getpass
import imaplib
import os
import sys
from pathlib import Path

from auth import (
    DEFAULT_IMAP_HOST,
    DEFAULT_IMAP_PORT,
    IMAP_PASSWORD_KEY,
    REPO_ROOT,
    sign_in_value,
    stored_imap_password,
)

def save_env(env_file: Path, key: str, value: str) -> None:
    from dotenv import set_key

    env_file.parent.mkdir(parents=True, exist_ok=True)
    env_file.touch(exist_ok=True)
    set_key(str(env_file), key, value, quote_mode="never")
    os.environ[key] = value


SIGN_IN_INTRO = """Shipd signs you in with a code it emails you. With an app password for that
mailbox (IMAP), the agent reads the code itself and signs in headlessly; without
one you type the code in a headed reviewer session."""


# Set to "manual" when the person skips the question: asked once, not every run.
SIGN_IN_CHOICE_KEY = "SHIPD_SIGN_IN"


def sign_in_settings(env_file: Path) -> tuple[str, bool]:
    """(AUTH_EMAIL, whether a mailbox password is available)."""
    from dotenv import dotenv_values

    saved = dotenv_values(env_file) if env_file.exists() else {}

    def setting(key: str) -> str:
        return sign_in_value(key, os.getenv(key)) or sign_in_value(key, saved.get(key))

    return setting("AUTH_EMAIL"), bool(setting("AUTH_PASSWORD") or stored_imap_password())


def check_sign_in(env_file: Path) -> int:
    """Print whether sign-in is configured (names only, no values); 1 when it is not."""
    email, has_password = sign_in_settings(env_file)
    missing = [key for key, found in (("AUTH_EMAIL", email), ("AUTH_PASSWORD", has_password)) if not found]
    if missing:
        print(f"WARNING: Missing credentials: {' '.join(missing)}")
        return 1
    print("Auth credentials: configured")
    return 0


def sign_in_skipped(env_file: Path) -> bool:
    from dotenv import dotenv_values

    saved = dotenv_values(env_file) if env_file.exists() else {}
    return (os.getenv(SIGN_IN_CHOICE_KEY) or saved.get(SIGN_IN_CHOICE_KEY) or "").strip().lower() == "manual"


def _skip_sign_in(env_file: Path, message: str) -> None:
    save_env(env_file, SIGN_IN_CHOICE_KEY, "manual")
    print(f"{message} Sign in in a headed reviewer session. "
          f"Remove {SIGN_IN_CHOICE_KEY} from .env to be asked again.")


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
    saved. Enter skips so you can sign in by hand."""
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


def main() -> int:
    parser = argparse.ArgumentParser(description="Configure Shipd reviewer sign-in.")
    parser.add_argument("--env-file", type=Path, default=REPO_ROOT / ".env")
    parser.add_argument("--check", action="store_true", help="Report what is missing; ask nothing.")
    args = parser.parse_args()
    env_file = args.env_file.expanduser()
    if args.check:
        return check_sign_in(env_file)
    if sys.stdin.isatty():
        ask_sign_in(env_file)
    return 0


if __name__ == "__main__":
    sys.exit(main())
