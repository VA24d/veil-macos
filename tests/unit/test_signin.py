"""The saved Claude sign-in for `veil claude`: kept encrypted, never shown."""

import pytest

from veil import signin
from veil.crypto import age
from veil.errors import VeilError
from veil.exitcodes import ExitCode

IDENTITY = age.generate_identity()
TOKEN = "sk-ant-oat01-" + "a1B2_c-3" * 10  # made up
OTHER = "sk-ant-oat01-" + "Z9y8-x_7" * 10


@pytest.fixture
def config(tmp_path):
    return tmp_path / "config"


def test_save_find_forget(config):
    saved = signin.save(config, IDENTITY.recipient, f"  {TOKEN}\n")
    path = config / signin.FILE
    assert path.stat().st_mode & 0o777 == 0o600
    assert TOKEN.encode() not in path.read_bytes()
    found = signin.find(config, IDENTITY, {})
    assert found == saved == signin.Credential(signin.OAUTH, TOKEN)
    assert found.header == ("authorization", f"Bearer {TOKEN}")
    assert signin.forget(config) is True
    assert not path.exists()
    assert signin.forget(config) is False
    assert signin.find(config, IDENTITY, {}) is None


def test_the_secret_is_not_in_the_repr():
    for variable in (signin.OAUTH, signin.API_KEY):
        assert TOKEN not in repr(signin.Credential(variable, TOKEN))


@pytest.mark.parametrize(
    "token", ["", "sk-ant-api03-" + "a" * 80, "sk-ant-oat01-short", TOKEN + " " + OTHER]
)
def test_what_is_not_a_setup_token_is_refused_and_not_repeated(config, token):
    with pytest.raises(VeilError) as error:
        signin.save(config, IDENTITY.recipient, token)
    assert error.value.exit_code == ExitCode.USAGE
    if token:
        assert token not in str(error.value)
        assert token not in repr(error.value)
    assert not (config / signin.FILE).exists()


def test_a_saved_sign_in_that_cannot_be_read_is_an_error_without_the_token(config):
    signin.save(config, IDENTITY.recipient, TOKEN)
    with pytest.raises(VeilError) as error:  # never falls back to the shell's
        signin.find(config, age.generate_identity(), {signin.API_KEY: "made-up"})
    assert TOKEN not in str(error.value)


def test_saved_then_api_key_then_oauth_token(config):
    env = {signin.OAUTH: " from-shell-oauth ", signin.API_KEY: "from-shell-key"}
    found = signin.find(config, IDENTITY, env)
    assert (found.variable, found.header) == (signin.API_KEY, ("x-api-key", "from-shell-key"))
    found = signin.find(config, IDENTITY, {**env, signin.API_KEY: "  "})
    assert found == signin.Credential(signin.OAUTH, "from-shell-oauth")
    signin.save(config, IDENTITY.recipient, TOKEN)
    assert signin.find(config, IDENTITY, env) == signin.Credential(signin.OAUTH, TOKEN)


def test_the_token_is_found_between_terminal_escapes():
    output = (
        f"\x1b[2J\x1b]0;title\x07Your token:\r\n\x1b[1;33m{TOKEN}\x1b[0m\r\n"
        f"again \x1b[32m{TOKEN}\x1b(B\x1b[m"
    ).encode()
    assert signin.token_in(output) == TOKEN


@pytest.mark.parametrize("output", [b"", b"no token here", f"{TOKEN}\n{OTHER}\n".encode()])
def test_no_token_or_two_give_none(output):
    assert signin.token_in(output) is None
