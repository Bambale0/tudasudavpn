import pytest

from tudasudavpn.config import Settings, can_admin, parse_admin_ids


def test_parse_admin_ids():
    assert parse_admin_ids(" 123,456,123 ") == frozenset({123, 456})


def test_empty_allowlist_denies_access():
    assert parse_admin_ids("") == frozenset()
    assert not can_admin(123, "private", parse_admin_ids(""))


@pytest.mark.parametrize("raw", ["0", "-1", "abc", "1,", "1,,2", "+2", "１２", str(2**52)])
def test_invalid_admin_ids(raw):
    with pytest.raises(ValueError):
        parse_admin_ids(raw)


@pytest.mark.parametrize(
    ("user_id", "chat_type", "expected"),
    [(123, "private", True), (456, "private", False), (None, "private", False),
     (123, "group", False), (123, "supergroup", False), (123, "channel", False)],
)
def test_admin_access(user_id, chat_type, expected):
    assert can_admin(user_id, chat_type, frozenset({123})) is expected


def test_missing_token():
    with pytest.raises(ValueError, match="BOT_TOKEN"):
        Settings.from_env({})


def test_token_not_in_repr():
    settings = Settings.from_env({"BOT_TOKEN": "test-secret", "ADMIN_IDS": "123"})
    assert "test-secret" not in repr(settings)
