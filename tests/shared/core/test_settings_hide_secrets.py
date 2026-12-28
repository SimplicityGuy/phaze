"""A settings error never prints a secret's value (phaze-64ozp).

Pydantic puts ``input_value`` into a validation error's text, and for a model-level validator that
value is the whole settings dict: a production api with a passwordless Redis URL printed
``PHAZE_OPERATOR_PASSWORD`` into its startup log. ``hide_input_in_errors`` on the shared settings
config (``phaze.config_base.BaseSettings``) removes every input from the text; the message still
names what is wrong.
"""

from __future__ import annotations

import traceback
from typing import TYPE_CHECKING

from pydantic import ValidationError
import pytest

from phaze.config_agent import AgentSettings
from phaze.config_control import ControlSettings


if TYPE_CHECKING:
    from pathlib import Path


SECRET = "test-only-secret-value-7731"


def _clear(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("PHAZE_OPERATOR_PASSWORD", "PHAZE_OPERATOR_PASSWORD_FILE", "PHAZE_CONTROL_ENV", "PHAZE_REDIS_URL", "REDIS_PASSWORD", "PHAZE_ROLE"):
        monkeypatch.delenv(name, raising=False)


def test_a_model_level_error_names_the_problem_and_not_the_password(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear(monkeypatch)
    monkeypatch.setenv("PHAZE_CONTROL_ENV", "production")
    monkeypatch.setenv("PHAZE_REDIS_URL", "redis://valkey.invalid:6379/0")  # passwordless; never connected
    monkeypatch.setenv("PHAZE_OPERATOR_PASSWORD", SECRET)
    with pytest.raises(ValidationError) as caught:
        ControlSettings()
    text = str(caught.value) + repr(caught.value)
    assert "requires a password in redis_url" in text
    # Pydantic shortens a long input_value from the middle, so whether this one secret survives the cut depends on dict
    # order. The value must not be printed at all.
    assert "input_value" not in text
    assert SECRET not in text


def test_a_field_level_error_names_the_setting_and_not_the_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear(monkeypatch)
    monkeypatch.setenv("PHAZE_OPERATOR_PASSWORD", SECRET)
    monkeypatch.setenv("PHAZE_CONTROL_ENV", f"not-a-mode-{SECRET}")
    with pytest.raises(ValidationError) as caught:
        ControlSettings()
    text = str(caught.value) + repr(caught.value)
    assert "PHAZE_CONTROL_ENV" in text
    assert "input_value" not in text
    assert SECRET not in text


def test_agent_settings_hide_their_token_too(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear(monkeypatch)
    monkeypatch.setenv("PHAZE_ROLE", "agent")
    monkeypatch.setenv("PHAZE_AGENT_TOKEN", SECRET)
    monkeypatch.setenv("PHAZE_AGENT_ENV", f"not-a-mode-{SECRET}")
    with pytest.raises(ValidationError) as caught:
        AgentSettings()
    assert SECRET not in str(caught.value) + repr(caught.value)


def test_every_settings_class_hides_input_in_errors() -> None:
    for cls in (ControlSettings, AgentSettings):
        assert cls.model_config.get("hide_input_in_errors") is True, cls.__name__


@pytest.mark.parametrize(
    "endpoint", ["ftp://user:test-only-secret-value-7731@minio.invalid:9000", "user:test-only-secret-value-7731@minio.invalid:9000"]
)
def test_a_bad_bucket_endpoint_is_named_without_its_password(endpoint: str) -> None:
    from phaze.config_backends import BucketConfig

    with pytest.raises(ValidationError) as caught:
        BucketConfig(id="b", scope="shared", endpoint_url=endpoint, bucket="x", secret_access_key=SECRET)
    text = str(caught.value) + repr(caught.value)
    assert "endpoint_url must be a well-formed http(s) URL with a host" in text
    assert SECRET not in text
    assert "input_value" not in text


KEY_ID = "TESTONLYKEYID7731"


@pytest.mark.parametrize(
    "endpoint",
    [
        # urlparse's own ValueError quotes the whole netloc when it changes under NFKC (a fullwidth solidus here).
        f"https://user:{SECRET}\uff0f@minio.invalid:9000",
        # An unclosed IPv6 bracket: urlparse raises before any scheme check runs.
        f"https://user:{SECRET}@[minio.invalid:9000",
        # No scheme: the key id parses AS the scheme, so the message must not name it.
        f"{KEY_ID}:{SECRET}@minio.invalid:9000",
    ],
    ids=["nfkc-netloc", "bracketed-host", "keyid-no-scheme"],
)
def test_an_endpoint_urlparse_rejects_is_never_echoed_nor_chained(endpoint: str) -> None:
    from phaze.config_backends import BucketConfig

    with pytest.raises(ValidationError) as caught:
        BucketConfig(id="b", scope="shared", endpoint_url=endpoint, bucket="x", secret_access_key=SECRET)
    # The whole printed traceback, every chained exception included, and the structured errors without the raw
    # input (pydantic keeps the input on the exception by design, whatever hide_input_in_errors says; phaze
    # never prints a bucket's errors() -- runtime_config excludes buckets -- so the message and ctx are what matter).
    text = "".join(traceback.format_exception(caught.value)) + repr(caught.value.errors(include_input=False)) + repr(caught.value)
    assert "endpoint_url must be a well-formed http(s) URL with a host" in text
    for leak in (SECRET, KEY_ID, KEY_ID.lower(), "NFKC", "minio.invalid"):
        assert leak not in text, leak


def test_a_known_wrong_scheme_is_still_named() -> None:
    from phaze.config_backends import BucketConfig

    with pytest.raises(ValidationError, match="got scheme 'ftp'"):
        BucketConfig(id="b", scope="shared", endpoint_url="ftp://minio.invalid:9000", bucket="x", secret_access_key=SECRET)


def test_the_registry_loader_never_prints_a_bucket_secret(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Through load_backend_registry (startup and the hot reload log both print this error's text)."""
    from phaze.config_control import load_backend_registry

    toml = tmp_path / "backends.toml"
    for body in (
        f'[[buckets]]\nid = "b"\nscope = "shared"\nendpoint_url = "ftp://user:{SECRET}@minio.invalid:9000"\nbucket = "x"\n',
        f'buckets = "not-a-list-{SECRET}"\n',
        f'[[buckets]]\nid = "b"\nscope = "nope"\nendpoint_url = "https://minio.invalid"\nbucket = "x"\nsecret_access_key = "{SECRET}"\n',
    ):
        toml.write_text(body, encoding="utf-8")
        monkeypatch.setenv("PHAZE_BACKENDS_CONFIG_FILE", str(toml))
        with pytest.raises(ValidationError) as caught:
            load_backend_registry(ControlSettings.model_config)
        text = str(caught.value) + repr(caught.value)
        assert SECRET not in text, text
        assert "input_value" not in text
