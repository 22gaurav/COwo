#!/usr/bin/env python3
"""Switch the local .env to real Clerk sign-in, or back to the demo people.

  python3 scripts/setup_clerk.py pk_test_...    use Clerk
  python3 scripts/setup_clerk.py --off          use Alice, Bob, Priya and Sam again
  python3 scripts/setup_clerk.py --print pk_... print the settings, change nothing

Only the publishable key is needed. It is public, and Clerk's address is encoded in it.
"""

import base64
import binascii
import re
import sys
from pathlib import Path

ENV = Path(__file__).resolve().parents[1] / ".env"


def clerk_settings(key: str) -> dict[str, str]:
    if key.startswith("sk_"):
        sys.exit("That is the secret key. COwo does not need it. Use the publishable key (pk_test_...).")
    match = re.fullmatch(r"pk_(?:test|live)_([A-Za-z0-9+/=_-]+)", key)
    try:
        body = match.group(1) if match else ""
        host = base64.b64decode(body + "=" * (-len(body) % 4), altchars=b"-_").decode()
    except (binascii.Error, UnicodeDecodeError):
        host = ""
    if not re.fullmatch(r"[a-z0-9.-]+\.[a-z]+\$", host):
        sys.exit("This is not a complete Clerk publishable key. Copy it again from Clerk's API keys page.")
    issuer = f"https://{host[:-1]}"
    return {
        "CLERK_ISSUER": issuer,
        "CLERK_JWKS_URL": f"{issuer}/.well-known/jwks.json",
        "NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY": key,
    }


def main(args: list[str]) -> None:
    if len(args) == 2 and args[0] == "--print":
        print("\n".join(f"{name}={value}" for name, value in clerk_settings(args[1]).items()))
        return
    if len(args) != 1:
        sys.exit(__doc__)
    if args[0] == "--off":
        values = {
            "DEV_AUTH_BYPASS": "true",
            "CLERK_ENABLED": "false",
            "NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY": "",
        }
    else:
        values = {"DEV_AUTH_BYPASS": "false", "CLERK_ENABLED": "true", **clerk_settings(args[0])}
    if not ENV.exists():
        sys.exit("There is no .env yet. Run python3 scripts/init_env.py first.")
    text = ENV.read_text(encoding="utf-8")
    for name, value in values.items():
        text, count = re.subn(rf"(?m)^{name}=.*$", lambda _, line=f"{name}={value}": line, text)
        if not count:
            text += f"\n{name}={value}\n"
    ENV.write_text(text, encoding="utf-8")
    print("Updated .env. Now run: docker compose up --build")


if __name__ == "__main__":
    main(sys.argv[1:])
