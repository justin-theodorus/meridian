from pathlib import Path

import pytest

from meridian.environment import MissingSettingError
from meridian.gateway import GatewaySettings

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


def test_credential_check_limit_is_read_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MERIDIAN_GATEWAY_CREDENTIAL_CHECK_LIMIT", "3")
    monkeypatch.setenv("MERIDIAN_GATEWAY_CREDENTIAL_CHECK_WINDOW_SECONDS", "120")

    settings = GatewaySettings.from_env()

    assert (settings.credential_check_limit, settings.credential_check_window_seconds) == (3, 120)


def test_submit_limit_is_read_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MERIDIAN_GATEWAY_SUBMIT_LIMIT", "5")
    monkeypatch.setenv("MERIDIAN_GATEWAY_SUBMIT_WINDOW_SECONDS", "60")

    settings = GatewaySettings.from_env()

    assert (settings.submit_limit, settings.submit_window_seconds) == (5, 60)


def test_submit_limit_has_a_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MERIDIAN_GATEWAY_SUBMIT_LIMIT", raising=False)
    monkeypatch.delenv("MERIDIAN_GATEWAY_SUBMIT_WINDOW_SECONDS", raising=False)

    settings = GatewaySettings.from_env()

    assert (settings.submit_limit, settings.submit_window_seconds) == (100, 10)


@pytest.mark.parametrize(
    "name",
    [
        "MERIDIAN_GATEWAY_SUBMIT_LIMIT",
        "MERIDIAN_GATEWAY_SUBMIT_WINDOW_SECONDS",
        "MERIDIAN_GATEWAY_CREDENTIAL_CHECK_LIMIT",
        "MERIDIAN_GATEWAY_CREDENTIAL_CHECK_WINDOW_SECONDS",
    ],
)
@pytest.mark.parametrize("value", ["", "0", "-1", "1.5", "many", "1000001"])
def test_unusable_limit_is_refused(name: str, value: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(name, value)

    with pytest.raises(ValueError, match=name):
        GatewaySettings.from_env()


def test_simulator_is_connected_only_when_its_url_is_given(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MERIDIAN_SIMULATOR_URL", raising=False)
    assert GatewaySettings.from_env().simulator_url is None

    monkeypatch.setenv("MERIDIAN_SIMULATOR_URL", "http://simulator.test:8100")
    assert GatewaySettings.from_env().simulator_url == "http://simulator.test:8100"


@pytest.mark.parametrize("value", ["", "simulator:8100", "http://", "ftp://simulator"])
def test_unusable_simulator_url_is_refused(value: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MERIDIAN_SIMULATOR_URL", value)

    with pytest.raises(ValueError, match="MERIDIAN_SIMULATOR_URL"):
        GatewaySettings.from_env()


def test_ledger_url_is_read_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MERIDIAN_LEDGER_URL", "http://ledger.test")

    assert GatewaySettings.from_env().ledger_url == "http://ledger.test"


def test_dashboard_directory_is_read_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MERIDIAN_GATEWAY_DASHBOARD_DIR", raising=False)
    assert GatewaySettings.from_env().dashboard_directory is None

    monkeypatch.setenv("MERIDIAN_GATEWAY_DASHBOARD_DIR", "/srv/dashboard")
    assert GatewaySettings.from_env().dashboard_directory == Path("/srv/dashboard")


def test_address_of_the_ecbs_rates_can_be_changed(monkeypatch: pytest.MonkeyPatch) -> None:
    assert GatewaySettings.from_env().ecb_rates_url.startswith("https://www.ecb.europa.eu/")

    monkeypatch.setenv("MERIDIAN_ECB_RATES_URL", "http://fake-ecb:9001/daily.xml")

    assert GatewaySettings.from_env().ecb_rates_url == "http://fake-ecb:9001/daily.xml"
