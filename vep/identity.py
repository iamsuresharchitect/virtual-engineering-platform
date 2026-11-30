"""Engineer identities for the POC console.

POC stand-in for enterprise SSO: a reviewed users file with PBKDF2 password
hashes and roles. Swap `UserDirectory.authenticate` for an OIDC/SAML callback
when the change/security owner approves the SSO mechanism (open decision).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from dataclasses import dataclass
from pathlib import Path

ROLES = {"requester", "approver", "admin"}
AGENT_IDENTITY = "agent:virtual-engineer"
GATEWAY_IDENTITY = "service:policy-gateway"


@dataclass(frozen=True)
class User:
    username: str
    display_name: str
    roles: frozenset[str]

    def has(self, role: str) -> bool:
        return role in self.roles


def hash_password(password: str, salt: str | None = None) -> str:
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 310_000).hex()
    return f"pbkdf2_sha256${salt}${digest}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, salt, _ = stored.split("$")
    except ValueError:
        return False
    return hmac.compare_digest(hash_password(password, salt), stored)


class UserDirectory:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self._data = json.loads(self.path.read_text()) if self.path.exists() else {"users": {}}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self._data, indent=2) + "\n")
        self.path.chmod(0o600)

    def add(self, username: str, display_name: str, roles: set[str], password: str) -> None:
        bad = set(roles) - ROLES
        if bad:
            raise ValueError(f"unknown roles: {bad}")
        if username.startswith(("agent:", "service:")):
            raise ValueError("reserved identity prefix")
        self._data["users"][username] = {"display_name": display_name, "roles": sorted(roles),
                                         "password_hash": hash_password(password)}

    def get(self, username: str) -> User | None:
        u = self._data["users"].get(username)
        return User(username, u["display_name"], frozenset(u["roles"])) if u else None

    def authenticate(self, username: str, password: str) -> User | None:
        u = self._data["users"].get(username)
        if u and verify_password(password, u["password_hash"]):
            return self.get(username)
        return None

    def all(self) -> list[User]:
        return [self.get(n) for n in sorted(self._data["users"])]  # type: ignore[misc]
