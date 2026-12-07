"""Typed Dropi errors, shared by every Dropi client (MCP and legacy HTTP).

No imports from `app.*`: this module sits at the bottom of the dependency graph.

- `DropiUnavailable`: transient (network, timeout, 5xx). Safe to try again later.
- `DropiAuthError`: the session is dead (401). Retrying will not help; the owner must reconnect.
- `DropiRejected`: Dropi answered with an error. Never retried blindly.
- `DropiNoFunds`: a DropiRejected whose cause is an empty wallet; the owner must top it up.
"""

import re


class DropiError(RuntimeError):
    """Base class of every Dropi failure."""


class DropiUnavailable(DropiError):
    """Transient failure: network, timeout, 5xx. Retryable."""


class DropiAuthError(DropiUnavailable):
    """401 or a dead session: does not consume attempts, raises an alert."""


class DropiRejected(DropiError):
    """Dropi replied with an error (tool is_error or JSON-RPC error): do not retry."""

    def __init__(self, message: str, detail: str = "") -> None:
        super().__init__(message)
        self.detail = detail


class DropiNoFunds(DropiRejected):
    """The Dropi wallet cannot cover the order (COD needs balance >= the freight). Retrying with
    another carrier cannot help: the owner has to top up the wallet."""

    def __init__(self, message: str, detail: str = "", minimum: int | None = None) -> None:
        super().__init__(message, detail)
        self.minimum = minimum


_NO_FUNDS = re.compile(r"saldo\s+insuficiente|no\s+posee\s+saldo", re.IGNORECASE)
_MINIMUM = re.compile(r"m[ií]nimo\s+requerido\s*:?\s*\$?\s*([\d.,]+)", re.IGNORECASE)


def no_funds_minimum(text: object) -> tuple[bool, int | None]:
    """(is it a wallet-without-funds error, the minimum balance Dropi asks for if it says so)."""
    raw = str(text or "")
    if not _NO_FUNDS.search(raw):
        return False, None
    found = _MINIMUM.search(raw)
    digits = re.sub(r"\D", "", found.group(1)) if found else ""
    return True, int(digits) if digits else None


_LONG_NUMBER = re.compile(r"\d{7,}")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_SECRET = re.compile(
    r"(?:Bearer\s+\S+|(?:access_token|refresh_token|token)\s*[=:]\s*\S+)", re.IGNORECASE
)


def safe_error(text: object, limit: int = 500) -> str:
    """Error text that is fine to store and show: no phones, emails or tokens, capped."""
    out = re.sub(r"\s+", " ", str(text if text is not None else "")).strip()
    out = _SECRET.sub("[oculto]", out)
    out = _EMAIL.sub("[email]", out)
    out = _LONG_NUMBER.sub(lambda m: "•••" + m.group(0)[-4:], out)
    if len(out) > limit:
        out = out[: max(limit - 1, 0)].rstrip() + "…"
    return out
