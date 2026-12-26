from uuid import uuid4

import pytest

from meridian.gateway._vault import CredentialVault, UnreadableCredentialsError
from meridian.gateway.venue import VenueCredentials

CREDENTIALS = VenueCredentials(api_key="the-api-key", api_secret="the-api-secret")
ACCOUNT_ID = uuid4()


@pytest.fixture
def vault() -> CredentialVault:
    return CredentialVault(bytes(range(32)))


def test_credentials_come_back_with_the_same_master_key_and_account(
    vault: CredentialVault,
) -> None:
    sealed = vault.seal(ACCOUNT_ID, CREDENTIALS)

    assert CredentialVault(bytes(range(32))).unseal(ACCOUNT_ID, sealed) == CREDENTIALS


def test_sealed_credentials_show_no_plaintext_and_differ_every_time(
    vault: CredentialVault,
) -> None:
    first, second = (vault.seal(ACCOUNT_ID, CREDENTIALS) for _ in range(2))

    assert first != second
    assert b"the-api" not in first


def test_another_master_key_or_account_cannot_unseal(vault: CredentialVault) -> None:
    sealed = vault.seal(ACCOUNT_ID, CREDENTIALS)

    with pytest.raises(UnreadableCredentialsError):
        CredentialVault(bytes(32)).unseal(ACCOUNT_ID, sealed)
    with pytest.raises(UnreadableCredentialsError):
        vault.unseal(uuid4(), sealed)


def test_damage_anywhere_is_detected(vault: CredentialVault) -> None:
    sealed = vault.seal(ACCOUNT_ID, CREDENTIALS)

    for position in range(len(sealed)):
        damaged = bytearray(sealed)
        damaged[position] ^= 1
        with pytest.raises(UnreadableCredentialsError):
            vault.unseal(ACCOUNT_ID, bytes(damaged))
    for length in (0, 1, 60, len(sealed) - 1):
        with pytest.raises(UnreadableCredentialsError):
            vault.unseal(ACCOUNT_ID, sealed[:length])


def test_credentials_do_not_show_in_their_repr() -> None:
    assert "the-api" not in repr(CREDENTIALS)
