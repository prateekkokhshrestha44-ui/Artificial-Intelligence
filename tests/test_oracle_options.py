import pytest

from lattice import DeepSeekOracle, OpenAICompatOracle
from lattice.providers import build_oracle


def test_default_is_deepseek(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "k" * 20)
    assert isinstance(build_oracle(), DeepSeekOracle)


def test_custom_provider_uses_named_env_var(monkeypatch):
    monkeypatch.setenv("MY_KEY", "sekret-value-1234")
    o = build_oracle("https://api.example.com/v1", "m1", "MY_KEY")
    assert isinstance(o, OpenAICompatOracle) and o.base_url == "https://api.example.com/v1" and o.model == "m1"
    assert "sekret" not in repr(o)


def test_custom_provider_needs_a_model_and_a_key(monkeypatch):
    monkeypatch.delenv("ORACLE_API_KEY", raising=False)
    with pytest.raises(ValueError):
        build_oracle("https://api.example.com/v1", None)
    with pytest.raises(ValueError):
        build_oracle("https://api.example.com/v1", "m1")           # remote provider, no key


@pytest.mark.parametrize("url", ["http://localhost:11434/v1", "http://127.0.0.1:11434/v1"])
def test_local_server_needs_no_key(monkeypatch, url):
    monkeypatch.delenv("ORACLE_API_KEY", raising=False)
    assert build_oracle(url, "qwen2.5-coder:3b").model == "qwen2.5-coder:3b"


def test_plain_http_to_a_remote_host_is_still_refused(monkeypatch):
    monkeypatch.setenv("ORACLE_API_KEY", "k" * 20)
    with pytest.raises(ValueError):
        build_oracle("http://example.com/v1", "m")


def test_local_servers_get_a_longer_timeout_than_hosted_ones(monkeypatch):
    monkeypatch.setenv("ORACLE_API_KEY", "k" * 20)
    assert build_oracle("http://localhost:11434/v1", "m").timeout == 300
    assert build_oracle("https://api.example.com/v1", "m").timeout == 60
    assert build_oracle("https://api.example.com/v1", "m", timeout=5).timeout == 5
