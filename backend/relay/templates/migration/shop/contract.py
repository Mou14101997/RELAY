"""Logout invalidates the client's original session and clears its token.
Repeated logout is harmless. Every other session must remain usable.
"""

from dataclasses import dataclass


@dataclass
class Client:
    token: str | None
