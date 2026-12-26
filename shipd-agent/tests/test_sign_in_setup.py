# Tests for reviewer sign-in settings (auth/setup.py, auth/auth.py): the stored
# app password and the .env.example placeholders. Temp store and .env only; no
# keychain, mailbox or Shipd. The launcher side is in test_llm_setup.py.

from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from dotenv import dotenv_values

import auth
from auth import auth as auth_module
from auth import setup
from review.credentials import store_key

EMAIL = "reviewer@example.org"
PASSWORD = "fake-app-password-0123"
EXAMPLE_ENV = Path(__file__).resolve().parents[2] / ".env.example"


@pytest.fixture
def env_file(tmp_path, monkeypatch):
    """A repo .env path, with the credential store in a temp directory."""
    with patch.dict(os.environ, {}, clear=True):
        os.environ.update(
            HOME=str(tmp_path / "home"),
            SHIPD_CREDENTIAL_STORE="file",
            SHIPD_CONFIG_DIR=str(tmp_path / "config"),
        )
        monkeypatch.setattr(auth_module, "REPO_ROOT", tmp_path)
        yield tmp_path / ".env"


def copy_example(env_file: Path) -> None:
    env_file.write_text(EXAMPLE_ENV.read_text(encoding="utf-8"), encoding="utf-8")


def test_placeholders_are_the_values_env_example_ships():
    example = dotenv_values(EXAMPLE_ENV)
    assert auth.ENV_EXAMPLE_PLACEHOLDERS == {key: example[key] for key in ("AUTH_EMAIL", "AUTH_PASSWORD")}


def test_unedited_example_counts_as_unset(env_file):
    copy_example(env_file)
    assert setup.sign_in_settings(env_file) == ("", False)
    # The launcher exports .env before it asks.
    os.environ.update(auth.ENV_EXAMPLE_PLACEHOLDERS)
    assert setup.sign_in_settings(env_file) == ("", False)
    config = auth.load_auth_config()
    assert (config.auth_email, config.auth_password) == ("", "")


def test_placeholder_does_not_hide_a_real_value(env_file):
    copy_example(env_file)
    store_key(auth.IMAP_PASSWORD_KEY, PASSWORD)
    os.environ["AUTH_EMAIL"] = EMAIL
    assert setup.sign_in_settings(env_file) == (EMAIL, True)
    config = auth.load_auth_config()
    assert (config.auth_email, config.auth_password) == (EMAIL, PASSWORD)


def test_only_the_exact_placeholders_are_unset(env_file):
    env_file.write_text("AUTH_EMAIL=other-user@example.com\nAUTH_PASSWORD=your-imap-app-password-2\n", encoding="utf-8")
    assert setup.sign_in_settings(env_file) == ("other-user@example.com", True)
    assert auth.load_auth_config().auth_password == "your-imap-app-password-2"


def test_guided_setup_asks_when_the_example_is_unedited(env_file):
    copy_example(env_file)
    asked = []

    def answer(prompt):
        asked.append(prompt)
        return EMAIL if "email" in prompt else ""

    assert setup.ask_sign_in(env_file, read=answer, secret=lambda _: PASSWORD, check=lambda *_: "")
    assert asked[0].startswith("Shipd sign-in email")
    text = env_file.read_text(encoding="utf-8")
    assert f"AUTH_EMAIL={EMAIL}\n" in text
    assert PASSWORD not in text
    config = auth.load_auth_config()
    assert (config.auth_email, config.auth_password) == (EMAIL, PASSWORD)
    assert not setup.ask_sign_in(env_file, read=pytest.fail, secret=pytest.fail)


@pytest.mark.parametrize(
    "email, stored, code, line",
    [
        (EMAIL, True, 0, "Auth credentials: configured"),
        (EMAIL, False, 1, "WARNING: Missing credentials: AUTH_PASSWORD"),
        ("", True, 1, "WARNING: Missing credentials: AUTH_EMAIL"),
        ("", False, 1, "WARNING: Missing credentials: AUTH_EMAIL AUTH_PASSWORD"),
    ],
)
def test_check_names_what_is_missing(env_file, capsys, email, stored, code, line):
    os.environ["AUTH_EMAIL"] = email
    if stored:
        store_key(auth.IMAP_PASSWORD_KEY, PASSWORD)
    with patch.object(sys, "argv", ["setup", "--check", "--env-file", str(env_file)]):
        assert setup.main() == code
    captured = capsys.readouterr()
    assert captured.out.strip() == line
    assert PASSWORD not in captured.out + captured.err
    assert not env_file.exists()
