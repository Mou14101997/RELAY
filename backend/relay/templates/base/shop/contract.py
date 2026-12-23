"""Logout clears the client token. No server-side session record exists."""

from dataclasses import dataclass


@dataclass
class Client:
    token: str | None
