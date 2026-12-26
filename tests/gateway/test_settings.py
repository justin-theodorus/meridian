import pytest

from meridian.gateway import GatewaySettings
from meridian.gateway.settings import MissingSettingError

MASTER_KEY = "0f" * 32


@pytest.fixture(autouse=True)
def environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MERIDIAN_GATEWAY_DATABASE_URL", "postgresql://gateway_app:pw@db/gateway")
    monkeypatch.setenv("MERIDIAN_GATEWAY_MASTER_KEY", MASTER_KEY)


def test_master_key_is_read_from_the_environment_and_kept_out_of_the_repr() -> None:
    settings = GatewaySettings.from_env()

    assert settings.master_key == b"\x0f" * 32
    assert "\\x0f" not in repr(settings)


def test_gateway_needs_a_master_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MERIDIAN_GATEWAY_MASTER_KEY")

    with pytest.raises(MissingSettingError, match="MERIDIAN_GATEWAY_MASTER_KEY"):
        GatewaySettings.from_env()


@pytest.mark.parametrize("value", ["0f" * 31, "0f" * 33, "zz" * 32, "0f " * 32])
def test_malformed_master_key_is_refused_without_repeating_it(
    value: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MERIDIAN_GATEWAY_MASTER_KEY", value)

    with pytest.raises(ValueError, match="64 hexadecimal") as error:
        GatewaySettings.from_env()
    assert value not in str(error.value)
