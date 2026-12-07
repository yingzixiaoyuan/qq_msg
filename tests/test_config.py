import logging

import pytest

from sender.config import load_settings
from sender.logging_setup import RedactingFormatter
from sender.models import ConfigError


def test_environment_over_file_and_canonical_over_alias(tmp_path):
    path = tmp_path / ".env"
    path.write_text('QQ_APP_ID=file-id\nexport AppSecret="file#secret" # comment\nQQ_API_BASE_URL=http://127.0.0.1:8000/\n')
    settings = load_settings({"AppID": "env-id"}, env_file=path)
    assert settings.qq_app_id == "env-id"
    assert settings.qq_app_secret == "file#secret"
    assert settings.qq_api_base_url == "http://127.0.0.1:8000"
    assert settings.mock
    assert load_settings({"QQ_APP_ID": "canonical", "AppID": "alias"}, env_file=path).qq_app_id == "canonical"


@pytest.mark.parametrize("url", [
    "http://localhost:1234", "http://192.0.2.10", "https://secret@example.com", "https://example.com/?token=secret",
    "https://example.com:70000", "https://example.com#fragment", "ftp://example.com", "https://[broken",
])
def test_invalid_endpoint_does_not_disclose_values(tmp_path, monkeypatch, url):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ConfigError, match="QQ_API_BASE_URL") as error:
        load_settings({"AppID": "fake", "AppSecret": "private-credential", "QQ_API_BASE_URL": url})
    assert url not in str(error.value)
    assert "private-credential" not in str(error.value)


def test_does_not_read_envrc(tmp_path, monkeypatch):
    path = tmp_path / ".envrc"
    path.write_text("export AppID=unused\nexport AppSecret=unused-secret\n")
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ConfigError, match="QQ_APP_ID.*QQ_APP_SECRET"):
        load_settings({})


def test_redacts_formatted_logs():
    formatter = RedactingFormatter("app-shh", "local-shh")
    formatter.register_token("new-access-token")
    record = logging.LogRecord(
        "sender", logging.INFO, "", 0,
        'secret=%s api=local-shh token=%s {"clientSecret":"one-off"} Authorization: Bearer another-one',
        ("app-shh", "new-access-token"), None,
    )
    result = formatter.format(record)
    assert all(value not in result for value in ("app-shh", "local-shh", "new-access-token", "one-off", "another-one"))
    assert result.count("***") == 5


def test_service_config_optional_management_key_and_bounds_values(tmp_path):
    path = tmp_path / "config"
    path.write_text("QQ_APP_ID=appid\nQQ_APP_SECRET=appsecret\nSENDER_OUTBOX_LIMIT=2\n")
    assert load_settings({}, env_file=path, require_service=True).local.api_token == ""
    assert load_settings({"SENDER_API_TOKEN": ""}, env_file=path, require_service=True).local.api_token == ""
    with pytest.raises(ConfigError, match="SENDER_API_TOKEN"):
        load_settings({"SENDER_API_TOKEN": "invalid token"}, env_file=path, require_service=True)
    valid = load_settings({"SENDER_API_TOKEN": "secret-key"}, env_file=path, require_service=True)
    assert valid.outbox_limit == 2 and valid.reply_reserve == 0
    for key, value in (("SENDER_BIND_HOST", "0.0.0.0"), ("SENDER_PORT", "65536"), ("SENDER_REPLY_RESERVE", "2"),
                       ("SENDER_MESSAGE_TTL_SECONDS", "604801"), ("SENDER_GLOBAL_SEND_INTERVAL_SEC", "nan")):
        with pytest.raises(ConfigError, match=key):
            load_settings({"SENDER_API_TOKEN": "secret-key", key: value}, env_file=path, require_service=True)
