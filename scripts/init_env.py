#!/usr/bin/env python3
"""Create .env from .env.example with random local secrets. Never overwrites an existing .env."""

import base64
import os
import re
import secrets
from pathlib import Path

root = Path(__file__).resolve().parents[1]
target = root / ".env"
if target.exists():
    print(".env already exists, leaving it alone")
    raise SystemExit(0)

text = (root / ".env.example").read_text(encoding="utf-8")
generated = {
    "ADMIN_API_SECRET": secrets.token_urlsafe(32),
    "KEY_VAULT_MASTER_KEY": base64.b64encode(secrets.token_bytes(32)).decode(),
}
for name, value in generated.items():
    text, count = re.subn(rf"(?m)^{name}=[^\n]*$", lambda _, n=name, v=value: f"{n}={v}", text)
    assert count == 1, name
# Docker's env_file parser keeps trailing comments as part of the value on some versions.
text = re.sub(r"(?m)^([A-Z_]+=[^\s#]*)[ \t]+#.*$", r"\1", text)
target.touch(mode=0o600)
target.write_text(text, encoding="utf-8")
os.chmod(target, 0o600)
print("Created .env with random ADMIN_API_SECRET and KEY_VAULT_MASTER_KEY")
