"""Encrypts Venue credentials at rest with envelope encryption.

Each Account's credentials are encrypted with a random data key of their own, and that key with the
master key. The Account ID is authenticated, so credentials copied to another Account do not open.
"""

import json
import os
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from meridian.gateway.venue import VenueCredentials

MASTER_KEY_BYTES = 32

# version | nonce, encrypted data key | nonce, encrypted credentials
_VERSION = b"\x01"
_NONCE_BYTES = 12
_TAG_BYTES = 16
_DATA_KEY_END = len(_VERSION) + _NONCE_BYTES + MASTER_KEY_BYTES + _TAG_BYTES


class UnreadableCredentialsError(Exception):
    """The master key, the Account or the stored bytes are not those the credentials had."""


class CredentialVault:
    def __init__(self, master_key: bytes) -> None:
        if len(master_key) != MASTER_KEY_BYTES:
            raise ValueError(f"the master key must be {MASTER_KEY_BYTES} bytes")
        self._master_key = master_key

    def seal(self, account_id: UUID, credentials: VenueCredentials) -> bytes:
        data_key = AESGCM.generate_key(bit_length=256)
        plaintext = json.dumps([credentials.api_key, credentials.api_secret]).encode()
        return (
            _VERSION
            + _encrypt(self._master_key, data_key, account_id)
            + _encrypt(data_key, plaintext, account_id)
        )

    def unseal(self, account_id: UUID, sealed: bytes) -> VenueCredentials:
        if not sealed.startswith(_VERSION) or len(sealed) < _DATA_KEY_END + _NONCE_BYTES:
            raise UnreadableCredentialsError
        try:
            data_key = _decrypt(self._master_key, sealed[len(_VERSION) : _DATA_KEY_END], account_id)
            plaintext = _decrypt(data_key, sealed[_DATA_KEY_END:], account_id)
        except InvalidTag:
            raise UnreadableCredentialsError from None
        api_key, api_secret = json.loads(plaintext)
        return VenueCredentials(api_key=api_key, api_secret=api_secret)


def _encrypt(key: bytes, plaintext: bytes, account_id: UUID) -> bytes:
    nonce = os.urandom(_NONCE_BYTES)
    return nonce + AESGCM(key).encrypt(nonce, plaintext, account_id.bytes)


def _decrypt(key: bytes, sealed: bytes, account_id: UUID) -> bytes:
    return AESGCM(key).decrypt(sealed[:_NONCE_BYTES], sealed[_NONCE_BYTES:], account_id.bytes)
