import pytest

from tradesignals.config import ConfigError, env_bool, env_number, env_port


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("true", True),
        ("TRUE", True),
        ("1", True),
        ("yes", True),
        ("on", True),
        (" true ", True),
        ("false", False),
        ("False", False),
        ("0", False),
        ("no", False),
        ("off", False),
    ],
)
def test_env_bool_accepts_common_spellings(monkeypatch, raw, expected):
    monkeypatch.setenv("FLAG", raw)
    assert env_bool("FLAG", not expected) is expected


@pytest.mark.parametrize("raw", ["", "   "])
def test_env_bool_empty_uses_default(monkeypatch, raw):
    monkeypatch.setenv("FLAG", raw)
    assert env_bool("FLAG", True) is True
    assert env_bool("FLAG", False) is False


def test_env_bool_unset_uses_default(monkeypatch):
    monkeypatch.delenv("FLAG", raising=False)
    assert env_bool("FLAG", True) is True


@pytest.mark.parametrize("raw", ["flase", "2", "paper", "live"])
def test_env_bool_rejects_anything_else_instead_of_failing_open(monkeypatch, raw):
    monkeypatch.setenv("FLAG", raw)
    with pytest.raises(ValueError):
        env_bool("FLAG", True)


def test_env_number_parses_and_falls_back_to_the_default(monkeypatch):
    monkeypatch.setenv("LIMIT", " 12.5 ")
    assert env_number("LIMIT", 200) == 12.5
    monkeypatch.setenv("LIMIT", "7")
    assert env_number("LIMIT", 5, whole=True) == 7 and isinstance(env_number("LIMIT", 5, whole=True), int)
    for blank in ("", "   "):
        monkeypatch.setenv("LIMIT", blank)
        assert env_number("LIMIT", 200) == 200
    monkeypatch.delenv("LIMIT")
    assert env_number("LIMIT", 200) == 200


@pytest.mark.parametrize("raw", ["nan", "inf", "-inf", "0", "-5", "abc", "1,5"])
def test_env_number_rejects_values_that_would_switch_a_limit_off(monkeypatch, raw):
    monkeypatch.setenv("LIMIT", raw)
    with pytest.raises(ConfigError, match=r"LIMIT=.*greater than 0.*\.env"):  # names the setting and the fix
        env_number("LIMIT", 200)


def test_env_number_whole_rejects_fractions(monkeypatch):
    monkeypatch.setenv("LIMIT", "2.5")
    with pytest.raises(ConfigError, match="whole number"):
        env_number("LIMIT", 5, whole=True)


def test_env_port_range(monkeypatch):
    monkeypatch.setenv("PORT", "8900")
    assert env_port("PORT", 8788) == 8900
    monkeypatch.setenv("PORT", "70000")
    with pytest.raises(ConfigError, match="65535"):
        env_port("PORT", 8788)
