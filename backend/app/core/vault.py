"""AES-256-GCM vault for BYOK keys.

Each key gets a random 96-bit nonce. The row's identity is bound in as associated data, so a ciphertext
copied to another row, workspace or user does not decrypt. Rotation: move the old master key to
KEY_VAULT_PREVIOUS_KEYS, set a new KEY_VAULT_MASTER_KEY and raise KEY_VAULT_KEY_VERSION. Stored keys are
re-encrypted the next time they are used.
"""

import base64
import binascii
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import AppError
from app.models import ApiKey


def _decode(value: str) -> bytes:
    try:
        key = base64.b64decode(value, validate=True)
    except binascii.Error as exc:
        raise AppError(503, "VAULT_NOT_CONFIGURED", "The key vault is misconfigured on this server") from exc
    if len(key) != 32:
        raise AppError(503, "VAULT_NOT_CONFIGURED", "The key vault is misconfigured on this server")
    return key


def _master_keys() -> dict[int, bytes]:
    settings = get_settings()
    current = settings.key_vault_master_key.get_secret_value()
    if not current:
        raise AppError(
            503, "VAULT_NOT_CONFIGURED", "This server has no KEY_VAULT_MASTER_KEY, so it cannot store keys"
        )
    keys = {}
    for item in settings.key_vault_previous_keys.get_secret_value().split(","):
        version, _, value = item.strip().partition(":")
        if value:
            keys[int(version)] = _decode(value)
    keys[settings.key_vault_key_version] = _decode(current)
    return keys


def _associated_data(row: ApiKey) -> bytes:
    return f"{row.id}|{row.workspace_id}|{row.scope}|{row.owner_user_id}|{row.provider}".encode()


def seal(row: ApiKey, plaintext: str) -> None:
    version = get_settings().key_vault_key_version
    row.nonce = os.urandom(12)
    row.ciphertext = AESGCM(_master_keys()[version]).encrypt(
        row.nonce, plaintext.encode(), _associated_data(row)
    )
    row.key_version = version


async def unseal(db: AsyncSession, row: ApiKey) -> str:
    """Decrypts in memory for one request. Callers must never log or store the result."""
    key = _master_keys().get(row.key_version)
    try:
        if key is None:
            raise InvalidTag
        plaintext = AESGCM(key).decrypt(row.nonce, row.ciphertext, _associated_data(row)).decode()
    except InvalidTag as exc:
        raise AppError(
            409, "BYOK_KEY_UNREADABLE", "A stored API key can no longer be read. Paste it again."
        ) from exc
    if row.key_version != get_settings().key_vault_key_version:
        seal(row, plaintext)
        await db.flush()
    return plaintext
