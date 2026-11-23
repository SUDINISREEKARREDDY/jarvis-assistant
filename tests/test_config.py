"""Configuration validation: localhost-only binding, reserved port, local-only Ollama."""
import pytest

from backend.config import ConfigError, Settings, load_settings


def test_defaults_match_existing_deployment():
    s = load_settings({})
    assert (s.host, s.port) == ("127.0.0.1", 8001)
    assert s.ollama_url == "http://127.0.0.1:11434"
    assert s.primary_model == "qwen3:4b"
    assert s.fallback_model == "llama3.2:3b"
    assert s.enable_docs is False


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1", "127.0.0.2"])
def test_loopback_hosts_allowed(host):
    assert load_settings({"JARVIS_HOST": host}).host == host


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.20", "::", "example.com", "10.0.0.1"])
def test_non_loopback_host_refused(host):
    with pytest.raises(ConfigError, match="loopback"):
        load_settings({"JARVIS_HOST": host})


def test_port_8000_reserved_for_job_automation():
    with pytest.raises(ConfigError, match="Job Automation"):
        load_settings({"JARVIS_PORT": "8000"})


@pytest.mark.parametrize("port", ["80", "0", "70000", "abc", "8001.5"])
def test_invalid_ports_refused(port):
    with pytest.raises(ConfigError):
        load_settings({"JARVIS_PORT": port})


@pytest.mark.parametrize("url", [
    "http://192.168.1.5:11434",
    "http://example.com:11434",
    "ftp://127.0.0.1:11434",
    "127.0.0.1:11434",
    "http://user:pw@127.0.0.1:11434",
    "http://127.0.0.1:11434/?x=1",
])
def test_remote_or_malformed_ollama_url_refused(url):
    with pytest.raises(ConfigError):
        load_settings({"JARVIS_OLLAMA_URL": url})


def test_local_ollama_url_variants_allowed():
    assert load_settings({"JARVIS_OLLAMA_URL": "http://localhost:11434/"}).ollama_base_url == "http://localhost:11434"


@pytest.mark.parametrize("name", ["", "bad model", "x;rm -rf", "../etc", "a" * 200])
def test_invalid_primary_model_refused(name):
    with pytest.raises(ConfigError):
        load_settings({"JARVIS_PRIMARY_MODEL": name})


def test_empty_fallback_disables_it():
    assert load_settings({"JARVIS_FALLBACK_MODEL": ""}).fallback_model is None


def test_fallback_must_differ_from_primary():
    with pytest.raises(ConfigError):
        load_settings({"JARVIS_FALLBACK_MODEL": "qwen3:4b"})


@pytest.mark.parametrize("raw,expected", [("true", True), ("1", True), ("off", False), ("NO", False)])
def test_bool_parsing(raw, expected):
    assert load_settings({"JARVIS_ENABLE_DOCS": raw}).enable_docs is expected


def test_bad_bool_refused():
    with pytest.raises(ConfigError):
        load_settings({"JARVIS_ENABLE_DOCS": "maybe"})


@pytest.mark.parametrize("name,value", [
    ("JARVIS_MAX_MESSAGE_CHARS", "0"),
    ("JARVIS_MAX_BODY_BYTES", "10"),
    ("JARVIS_REQUEST_TIMEOUT", "0"),
    ("JARVIS_MAX_CONCURRENT_CHATS", "100"),
    ("JARVIS_LOG_LEVEL", "LOUD"),
])
def test_out_of_range_values_refused(name, value):
    with pytest.raises(ConfigError):
        load_settings({name: value})


def test_settings_object_validates_directly():
    with pytest.raises(ConfigError):
        Settings(host="0.0.0.0")


def test_body_limit_must_fit_message_limit():
    with pytest.raises(ConfigError, match="too small"):
        load_settings({"JARVIS_MAX_MESSAGE_CHARS": "8000", "JARVIS_MAX_BODY_BYTES": "65536"})
    s = load_settings({"JARVIS_MAX_MESSAGE_CHARS": "1000", "JARVIS_MAX_BODY_BYTES": "13024"})
    assert s.max_body_bytes == 13024
