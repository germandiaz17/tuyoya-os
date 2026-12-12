"""Dropi's official MCP server (https://mcp.dropi.co/mcp): the client TuyOS uses in production.

Why: the MCP is Dropi's supported interface; `McpDropi` adapts its tools to `DropiClient`.
CONTRACT (other modules code against exactly this; keep the names and signatures):
- `McpToolResult`: what one tool call returned.
- `DropiMcpSession`: `configured`, `call_tool(name, arguments)`, `list_tools()`.
- `get_dropi_mcp()`: the process-wide session.
Invariants:
- Auth is the OAuth login of `app.services.mcp_oauth` or the static DROPI_MCP_TOKEN.
- A JSON-RPC error from Dropi is kind "rejected" (never retried); transport errors are
  "network"/"timeout"; a dead session is "auth" and raises the "dropi" panel alert.
- `McpDropi` maps these to DropiRejected / DropiUnavailable / DropiAuthError.
- A tool error (is_error) from list_orders is never read as "no orders" (see find_orders).
On failure: typed DropiError subclasses; `safe_error` hides phones, emails and tokens.
Tests: tests/test_dropi_mcp.py, tests/test_mcp_errors.py, tests/test_dispatch_mcp.py
"""

import asyncio
import json
import logging
import re
import time
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from app.config import Settings, get_settings
from app.services import alerts
from app.services.dropi_errors import (
    DropiAuthError,
    DropiError,
    DropiNoFunds,
    DropiRejected,
    DropiUnavailable,
    no_funds_minimum,
    safe_error,
)
from app.services.mcp_oauth import McpOAuth, McpOAuthError

log = logging.getLogger(__name__)

CALL_TIMEOUT = 30  # seconds for connect + call


@dataclass(slots=True)
class McpToolResult:
    tool: str  # Dropi MCP tool name, e.g. "quote_shipping"
    text: str  # the tool's text output as Dropi returned it
    data: Any = None  # structured content (or the parsed text) when available
    is_error: bool = False
    ms: int = 0  # round-trip time
    extra: dict[str, Any] = field(default_factory=dict)


class DropiMcpError(RuntimeError):
    """The MCP server could not be reached or refused us (message safe to show).

    `kind`: "auth" (dead session), "timeout", "network", or "rejected" (Dropi answered with a
    JSON-RPC error: do not retry). `detail` is a sanitized text for the panel."""

    def __init__(self, message: str, kind: str = "network", detail: str = "") -> None:
        super().__init__(message)
        self.kind = kind
        self.detail = detail


# True while a "Dropi desconectado" alert raised by a failed call is waiting for a good call.
_auth_alert_raised = False


class McpUnauthorized(RuntimeError):
    """The MCP endpoint answered 401 (the SDK hides the status behind a generic error)."""


# --- TOON parser ---------------------------------------------------------------------------

_NUMBER = re.compile(r"^-?(0|[1-9]\d*)(\.\d+)?$")
_FIELD = re.compile(r'^(?:"[^"]*"|[^\s:"\[][^:]*?)(?:\[\d+\](?:\{[^}]*\})?)?:(?:\s|$)')
_TABLE = re.compile(r"^(?P<key>.+?)\[(?P<n>\d+)\](?:\{(?P<cols>[^}]*)\})?:\s*(?P<rest>.*)$")


def _unquote(text: str) -> str:
    body = text[1:-1]
    out, i = [], 0
    escapes = {"n": "\n", "t": "\t", "r": "\r", '"': '"', "\\": "\\"}
    while i < len(body):
        if body[i] == "\\" and i + 1 < len(body):
            out.append(escapes.get(body[i + 1], body[i + 1]))
            i += 2
        elif body[i] == '"' and body[i + 1 : i + 2] == '"':  # CSV style ""
            out.append('"')
            i += 2
        else:
            out.append(body[i])
            i += 1
    return "".join(out)


def _scalar(raw: str) -> Any:
    text = raw.strip()
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        return _unquote(text)
    if text == "null":
        return None
    if text == "true":
        return True
    if text == "false":
        return False
    if _NUMBER.match(text):
        return float(text) if "." in text else int(text)
    return text


def _split_row(line: str) -> list[str]:
    cells, buf, quoted, i = [], [], False, 0
    while i < len(line):
        ch = line[i]
        if quoted:
            buf.append(ch)
            if ch == "\\" and i + 1 < len(line):
                buf.append(line[i + 1])
                i += 1
            elif ch == '"':
                quoted = False
        elif ch == '"':
            quoted = True
            buf.append(ch)
        elif ch == ",":
            cells.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
        i += 1
    cells.append("".join(buf))
    return cells


def _key(raw: str) -> str:
    raw = raw.strip()
    return _unquote(raw) if len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"' else raw


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _parse_block(lines: list[str], i: int, indent: int) -> tuple[dict[str, Any], int]:
    result: dict[str, Any] = {}
    while i < len(lines):
        line = lines[i]
        level = _indent(line)
        if level < indent:
            break
        if level > indent:  # stray deeper line without a parent: skip it
            i += 1
            continue
        content = line.strip()
        table = _TABLE.match(content)
        if table:
            n, rest = int(table["n"]), table["rest"].strip()
            key = _key(table["key"])
            i += 1
            if table["cols"] is not None:
                cols = [_key(c) for c in _split_row(table["cols"])]
                rows = []
                while i < len(lines) and len(rows) < n and _indent(lines[i]) > indent:
                    cells = [_scalar(c) for c in _split_row(lines[i].strip())]
                    cells += [None] * (len(cols) - len(cells))
                    rows.append(dict(zip(cols, cells, strict=False)))
                    i += 1
                result[key] = rows
            elif rest:  # inline primitive array: tags[2]: a,b
                result[key] = [_scalar(c) for c in _split_row(rest)]
            else:  # list of primitives or of objects, one per "- " line
                items = []
                while i < len(lines) and _indent(lines[i]) > indent and len(items) < n:
                    hyphen = _indent(lines[i])
                    body = lines[i].strip().removeprefix("- ")
                    i += 1
                    if _FIELD.match(body):  # "- key: value": an object, more fields below
                        sub = [" " * (hyphen + 2) + body]
                        while i < len(lines) and _indent(lines[i]) > hyphen:
                            sub.append(lines[i])
                            i += 1
                        items.append(_parse_block(sub, 0, hyphen + 2)[0])
                    else:
                        items.append(_scalar(body))
                result[key] = items
            continue
        # key: value, or key: followed by an indented block
        if content.startswith('"'):
            end = content.find('"', 1)
            while end != -1 and content[end - 1] == "\\":
                end = content.find('"', end + 1)
            colon = content.find(":", end) if end != -1 else -1
        else:
            colon = content.find(":")
        if colon == -1:
            i += 1  # free text without a key (e.g. a plain message): ignore
            continue
        key, value = _key(content[:colon]), content[colon + 1 :].strip()
        i += 1
        if value:
            result[key] = _scalar(value)
        elif i < len(lines) and _indent(lines[i]) > indent:
            result[key], i = _parse_block(lines, i, _indent(lines[i]))
        else:
            result[key] = {}
    return result, i


def parse_toon(text: str) -> dict[str, Any]:
    """Parse Dropi's TOON text into dicts and lists of dicts.

    Handles `key: value`, 2-space nesting and tables `name[N]{col,col}:` followed by N indented CSV
    rows. Plain JSON text is accepted too. Never raises on "no data" texts: returns {}.
    """
    stripped = (text or "").strip()
    if stripped.startswith(("{", "[")):  # some servers return plain JSON
        try:
            parsed = json.loads(stripped)
            return parsed if isinstance(parsed, dict) else {"items": parsed}
        except ValueError:
            pass
    lines = [ln.rstrip() for ln in (text or "").splitlines() if ln.strip()]
    result, _ = _parse_block(lines, 0, _indent(lines[0]) if lines else 0)
    return result


# --- connection ----------------------------------------------------------------------------

Connector = Callable[[str, str], AbstractAsyncContextManager[Any]]
_connector: Connector | None = None


def set_connector(connector: Connector | None) -> None:
    """Tests inject a fake `(url, token) -> async context manager yielding a ClientSession`."""
    global _connector
    _connector = connector


@asynccontextmanager
async def _sdk_connector(url: str, token: str) -> AsyncIterator[Any]:
    from mcp import ClientSession
    from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

    headers = {"Authorization": f"Bearer {token}"}
    statuses: list[int] = []

    async def remember_status(response: Any) -> None:
        statuses.append(response.status_code)

    async with create_mcp_http_client(headers=headers) as http:
        http.event_hooks["response"].append(remember_status)
        try:
            async with streamable_http_client(url, http_client=http) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    yield session
        except BaseException as exc:
            if 401 in statuses and not isinstance(exc, McpUnauthorized):
                raise McpUnauthorized("401") from exc
            raise


def _walk(exc: BaseException) -> list[BaseException]:
    found, stack = [], [exc]
    while stack:
        current = stack.pop()
        found.append(current)
        stack.extend(getattr(current, "exceptions", ()) or ())
        for nxt in (current.__cause__, current.__context__):
            if nxt is not None and nxt not in found:
                stack.append(nxt)
    return found


def _rpc_error(exc: BaseException) -> Any | None:
    """The JSON-RPC error carried by `exc` (MCPError / McpError), found by duck typing."""
    error = getattr(exc, "error", None)
    if error is not None and hasattr(error, "code") and hasattr(error, "message"):
        return error
    return None


def _rejection(exc: BaseException) -> DropiMcpError | None:
    """Return a "rejected" DropiMcpError if a JSON-RPC error is inside `exc`, else None.

    Dropi answered with an error, so asking again will not change it (no retry).
    """
    for item in _walk(exc):
        error = _rpc_error(item)
        if error is None:
            continue
        message = str(error.message)
        data = getattr(error, "data", None)
        detail = f"{message} (código {error.code})"
        if data:
            try:
                detail += " · " + json.dumps(data, ensure_ascii=False, default=str)
            except (TypeError, ValueError):
                detail += f" · {data}"
        return DropiMcpError(
            f"Dropi respondió con error: {message}", kind="rejected", detail=safe_error(detail)
        )
    return None


def _is_unauthorized(exc: BaseException) -> bool:
    for item in _walk(exc):
        if isinstance(item, McpUnauthorized):
            return True
        response = getattr(item, "response", None)
        if getattr(response, "status_code", None) == 401:
            return True
        if _rpc_error(item) is not None:
            continue  # Dropi answered: its message may contain "401" by chance
        text = str(item).lower()
        if "401" in text or "unauthorized" in text:
            return True
    return False


def _to_result(name: str, raw: Any, ms: int) -> McpToolResult:
    text = "\n".join(
        c.text
        for c in (getattr(raw, "content", None) or [])
        if getattr(c, "text", None) is not None
    )
    structured = getattr(raw, "structured_content", None)
    data = structured
    if isinstance(data, dict) and set(data) == {"result"} and isinstance(data["result"], str):
        data = None  # a plain-text tool wrapped by the SDK: parse the text instead
    if data is None and text:
        try:
            data = parse_toon(text)
        except Exception:  # an unparseable text still goes back as text
            data = None
    return McpToolResult(
        tool=name, text=text, data=data, is_error=bool(getattr(raw, "is_error", False)), ms=ms
    )


class OpenConnection:
    """One live connection that several calls share (`async with session.open() as conn`)."""

    def __init__(self, client: Any) -> None:
        self._client = client

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> McpToolResult:
        started = time.monotonic()
        raw = await self._client.call_tool(name, arguments)
        return _to_result(name, raw, int((time.monotonic() - started) * 1000))

    async def list_tools(self) -> list[dict[str, Any]]:
        listed = await self._client.list_tools()
        return [
            {"name": t.name, "description": (getattr(t, "description", "") or "")}
            for t in listed.tools
        ]


class DropiMcpSession:
    """Calls tools on Dropi's MCP server with the connected account."""

    def __init__(self, oauth: McpOAuth | None = None, settings: Settings | None = None) -> None:
        self._settings = settings
        self._oauth = oauth or McpOAuth(settings)

    @property
    def settings(self) -> Settings:
        return self._settings or get_settings()

    @property
    def oauth(self) -> McpOAuth:
        return self._oauth

    @property
    def configured(self) -> bool:
        return bool(self.settings.dropi_mcp_token) or self._oauth.connected_sync()

    async def _token(self) -> str:
        try:
            token = await self._oauth.access_token()
        except McpOAuthError as exc:
            if not self.settings.dropi_mcp_token:
                raise DropiMcpError(str(exc), kind="auth", detail=safe_error(exc)) from exc
            token = None  # the login died: fall back to the static token
        token = token or self.settings.dropi_mcp_token
        if not token:
            raise DropiMcpError("Dropi no está conectado", kind="auth")
        return token

    def _connect(self, token: str) -> AbstractAsyncContextManager[Any]:
        return (_connector or _sdk_connector)(self.settings.dropi_mcp_url, token)

    @asynccontextmanager
    async def open(self) -> AsyncIterator[OpenConnection]:
        async with self._connect(await self._token()) as client:
            yield OpenConnection(client)

    async def _run(self, action: Callable[[OpenConnection], Any]) -> Any:
        """Run `action` on a connection; raise the dead-session alert on "auth" errors.

        Clears the alert once a later call succeeds, so the panel shows it only while it is true.
        """
        global _auth_alert_raised
        try:
            result = await self._run_once(action)
        except DropiMcpError as exc:
            if exc.kind == "auth":
                await self._alert_dead_session(str(exc))
            raise
        if _auth_alert_raised:
            _auth_alert_raised = False
            await alerts.clear_alert("dropi", session_factory=self._alert_factory())
        return result

    def _alert_factory(self) -> Any:
        return getattr(self._oauth, "_factory", None)

    async def _alert_dead_session(self, message: str) -> None:
        global _auth_alert_raised
        try:
            await alerts.raise_alert(
                "dropi", message, session_factory=self._alert_factory(), settings=self._settings
            )
            _auth_alert_raised = True
        except Exception:  # noqa: BLE001
            log.exception("could not raise the dropi alert")

    async def _run_once(self, action: Callable[[OpenConnection], Any]) -> Any:
        """Connect and run `action` with a 30 s timeout; on 401 refresh the login and retry once.

        Raises: DropiMcpError with kind "auth" (401 after refresh), "timeout", "rejected" (JSON-RPC
        error from Dropi) or "network".
        """
        for attempt in (1, 2):
            try:
                async with asyncio.timeout(CALL_TIMEOUT):
                    async with self.open() as conn:
                        return await action(conn)
            except DropiMcpError:
                raise
            except TimeoutError as exc:
                raise DropiMcpError(
                    "Dropi tardó demasiado en responder", kind="timeout"
                ) from exc
            except BaseException as exc:
                if isinstance(exc, asyncio.CancelledError | KeyboardInterrupt):
                    raise
                if _is_unauthorized(exc):
                    if attempt == 1:
                        try:
                            await self._oauth.refresh(force=True)
                            continue
                        except McpOAuthError:
                            pass  # static token or dead login: report below
                    raise DropiMcpError(
                        "Dropi rechazó la sesión (401); vuelve a conectar", kind="auth"
                    ) from exc
                rejected = _rejection(exc)
                if rejected is not None:
                    raise rejected from exc  # Dropi said no: asking again will not change it
                raise DropiMcpError(
                    f"No pude hablar con Dropi: {type(exc).__name__}: {str(exc)[:120]}",
                    kind="network",
                    detail=safe_error(exc),
                ) from exc
        raise DropiMcpError("Dropi no respondió")  # pragma: no cover

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> McpToolResult:
        return await self._run(lambda conn: conn.call_tool(name, arguments))

    async def list_tools(self) -> list[dict[str, Any]]:
        return await self._run(lambda conn: conn.list_tools())


_session: DropiMcpSession | None = None


def get_dropi_mcp() -> DropiMcpSession:
    """The process-wide MCP session (created on first use)."""
    global _session
    if _session is None:
        _session = DropiMcpSession()
    return _session


# --- DropiClient on top of the MCP ---------------------------------------------------------


def _fold(text: str) -> str:
    import unicodedata

    base = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", base).strip().lower()


def _digits(phone: str) -> str:
    """National number: digits only, without the country code (Colombian mobiles have 10)."""
    digits = re.sub(r"\D", "", str(phone or ""))
    return digits[-10:] if len(digits) > 10 else digits


def _rows(data: Any, *keys: str) -> list[dict[str, Any]]:
    if not isinstance(data, dict):
        return []
    for key in (*keys, "items"):
        value = data.get(key)
        if isinstance(value, list):
            return [r for r in value if isinstance(r, dict)]
    return []


def _num(value: Any) -> float | None:
    try:
        return None if value is None or value == "" else float(value)
    except (TypeError, ValueError):
        return None


def _leaves(data: Any) -> list[str]:
    if isinstance(data, dict):
        return [leaf for value in data.values() for leaf in _leaves(value)]
    if isinstance(data, list):
        return [leaf for value in data for leaf in _leaves(value)]
    return [] if data is None else [str(data)]


def _error_detail(result: McpToolResult) -> str:
    """What Dropi said about a failed call: its text, plus its structured data when that adds
    something. Sanitized and capped at 500 characters."""
    text = (result.text or "").strip()
    data = result.data
    extra = ""
    if isinstance(data, dict) and data:
        try:
            dumped = json.dumps(data, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            dumped = str(data)
        if not text:
            extra = dumped
        elif any(leaf and leaf not in text for leaf in _leaves(data)):
            extra = dumped[:200]
    if text and extra:
        return safe_error(f"{text} · {extra}", 500)
    return safe_error(text or extra or "sin respuesta", 500)


STOCK_PAGES = 3
STOCK_PAGE_SIZE = 100


def _units(value: Any) -> int:
    number = _num(value)
    return max(int(number), 0) if number is not None else 0


def _product_stock(pid: int, row: dict[str, Any]):
    """One list_products row -> ProductStock (a variation label is its attribute values)."""
    from app.services.dropi import ProductStock

    variations: dict[int, tuple[int, str]] = {}
    for var in _rows(row, "variations"):
        try:
            vid = int(var["id"])
        except (KeyError, TypeError, ValueError):
            continue
        values = [
            str(a.get("value")).strip()
            for a in _rows(var, "attributes")
            if a.get("value") not in (None, "")
        ]
        variations[vid] = (_units(var.get("stock")), " / ".join(values))
    total = sum(u for u, _ in variations.values()) if variations else _units(row.get("stock"))
    name = str(row.get("name") or "")
    return ProductStock(id=pid, name=name, stock=total, variations=variations)


HISTORY_WINDOW_DAYS = 89  # from..until spans at most 90 days, both ends included
HISTORY_PAGE = 100
HISTORY_MAX_PAGES = 100


class McpDropi:
    """`DropiClient` backed by Dropi's MCP tools (the connected Dropi account)."""

    def __init__(self, session: DropiMcpSession | None = None, settings: Settings | None = None):
        self._session = session or get_dropi_mcp()
        self._settings = settings

    @property
    def configured(self) -> bool:
        return self._session.configured

    async def _call(self, name: str, args: dict[str, Any]) -> McpToolResult:
        try:
            return await self._session.call_tool(name, args)
        except DropiMcpError as exc:
            if exc.kind == "auth":
                raise DropiAuthError(str(exc)) from exc
            if exc.kind == "rejected":
                raise DropiRejected(str(exc), exc.detail) from exc
            raise DropiUnavailable(str(exc)) from exc

    # --- orders ---------------------------------------------------------------------------

    async def get_orders(self, dropi_ids: list[str]):
        """Status of each Dropi order id via get_order; unknown or failed ids are skipped.

        Carrier comes from get_order, or from list_orders when the order has a guide but no carrier.
        """
        from app.services.dropi import DropiOrder
        found: list[DropiOrder] = []
        for dropi_id in dropi_ids:
            try:
                result = await self._call("get_order", {"id": str(dropi_id)})
            except DropiError as exc:
                log.warning("dropi mcp get_order %s: %s", dropi_id, exc)
                continue
            data = result.data
            if result.is_error or not isinstance(data, dict) or not data.get("status"):
                log.warning("dropi mcp get_order %s: unexpected answer", dropi_id)
                continue
            tracking = str(data["tracking_code"]) if data.get("tracking_code") else None
            carrier = data.get("shipping_company") or data.get("carrier") or None
            if tracking and not carrier:
                carrier = await self._carrier_from_list(str(dropi_id), data.get("created_at"))
            found.append(
                DropiOrder(
                    dropi_id=str(data.get("order_id") or dropi_id),
                    status=str(data["status"]),
                    tracking_code=tracking,
                    carrier=str(carrier) if carrier else None,
                )
            )
        return found

    async def _carrier_from_list(self, dropi_id: str, created_at: Any) -> str | None:
        """get_order has no carrier: list_orders does (shipping_company)."""
        from datetime import date, timedelta

        try:
            created = date.fromisoformat(str(created_at)[:10])
        except ValueError:
            created = date.today() - timedelta(days=60)
        args = {
            "text_to_search": dropi_id,
            "from": created.isoformat(),
            "until": (date.today() + timedelta(days=1)).isoformat(),
        }
        try:
            result = await self._call("list_orders", args)
        except DropiError:
            return None
        for row in _rows(result.data):
            if str(row.get("order_id")) == dropi_id and row.get("shipping_company"):
                return str(row["shipping_company"])
        return None

    async def wallet_balance(self) -> int | None:
        """Always None: the Dropi MCP has no wallet tool."""
        return None  # the MCP has no wallet tool

    async def find_orders(self, phone: str, name: str = "", days: int = 10):
        """Recent Dropi orders of this customer: list_orders by phone, then by name.

        Used before every create_order so a Shopify-uploaded order is linked, not duplicated.
        Rows are filtered by exact phone when one is given.
        Returns: the matching orders, or [] only when Dropi answered and nothing matched.
        Raises: DropiRejected if a term got a tool error and no term returned orders: "could not
        look" is not "nothing there", so dispatch must not create.
        """
        from datetime import datetime, timedelta
        from zoneinfo import ZoneInfo

        from app.services.dropi import DropiOrder

        settings = self._settings or get_settings()
        today = datetime.now(ZoneInfo(settings.timezone)).date()
        window = {
            "from": (today - timedelta(days=min(max(days, 1), 90))).isoformat(),
            "until": (today + timedelta(days=1)).isoformat(),
        }
        national = _digits(phone)
        terms = [t for t in (national, name.strip()) if t]
        failed: McpToolResult | None = None
        for term in terms:
            result = await self._call("list_orders", {"text_to_search": term, **window})
            if result.is_error:
                failed = failed or result
                continue
            rows = _rows(result.data)
            if national:
                rows = [r for r in rows if _digits(r.get("customer_phone", "")) == national]
            if rows:
                return [
                    DropiOrder(
                        dropi_id=str(r.get("order_id")),
                        status=str(r.get("status") or ""),
                        tracking_code=None,
                        carrier=str(r["shipping_company"]) if r.get("shipping_company") else None,
                    )
                    for r in rows
                    if r.get("order_id") is not None
                ]
        if failed is not None:
            # A tool error is not "nothing found": raising keeps dispatch from creating a duplicate.
            detail = _error_detail(failed)
            raise DropiRejected(f"list_orders: {detail[:120]}", detail=detail)
        return []

    async def order_history(self, since, until) -> list[dict[str, Any]]:
        """Every Dropi order created in [since, until] (dates), for the carrier study.

        list_orders is asked in windows of at most 90 days (`from`/`until`), page by page
        (`result_number` 100, `start` = rows already read). Rows are deduplicated by order id.
        Raises: DropiRejected on a tool error (a failed page is never "no orders"), plus the
        DropiError of the transport.
        """
        from datetime import timedelta

        found: dict[str, dict[str, Any]] = {}
        window_start = since
        while window_start <= until:
            window_end = min(window_start + timedelta(days=HISTORY_WINDOW_DAYS), until)
            start = 0
            for _ in range(HISTORY_MAX_PAGES):
                result = await self._call("list_orders", {
                    "from": window_start.isoformat(), "until": window_end.isoformat(),
                    "result_number": HISTORY_PAGE, "start": start,
                })
                if result.is_error:
                    detail = _error_detail(result)
                    raise DropiRejected(f"list_orders: {detail[:120]}", detail=detail)
                rows = _rows(result.data)
                fresh = 0
                for row in rows:
                    key = str(row.get("order_id") or "")
                    if key and key not in found:
                        found[key] = row
                        fresh += 1
                if len(rows) < HISTORY_PAGE or not fresh:
                    break
                start += len(rows)
            window_start = window_end + timedelta(days=1)
        return list(found.values())

    async def create_order(self, request):
        """Create the Dropi order; city and department go in Dropi's own spelling (E3.7).

        The canonical names come from search_cities and list_departments; if that lookup fails the
        upper-cased customer text is sent.
        Raises: DropiRejected when Dropi refuses the order.
        """
        from app.services.dropi import DropiCreated
        city, state = _plain_text(request.city).upper(), _plain_text(request.department).upper()
        try:  # E3.7: send Dropi's own spelling of the city and department
            target = None
            for name in _city_candidates(request.city, request.department):  # "Cali Valle"->"Cali"
                target = await self._resolve_city(name, request.department)
                if target:
                    break
            if target and target.get("name"):
                city = str(target["name"])
                state = await self._department_name(target.get("department_id")) or state
        except Exception:  # noqa: BLE001
            log.warning("dropi mcp create_order: could not resolve the city", exc_info=True)
        number = re.sub(r"\D", "", request.shop_order_number) or request.shop_order_number
        base: dict[str, Any] = {
            "name": _plain_text(request.name),
            "surname": _plain_text(request.surname),
            "dir": _plain_text(request.address),
            "state": state,
            "city": city,
            "phone": request.phone,
            "rate_type": request.rate_type,
            "products": [_order_line(p) for p in request.products],
        }
        if request.carrier_id:
            base["distribution_company_id"] = request.carrier_id
        # Dropi's core answers "core rejected the request" with no reason. Since 7-dic it refused
        # orders the web panel accepted; the same order went through with plain-ASCII text and
        # without shop_order_number. First attempt: that payload with the Shopify number in the
        # notes. Second: only the required fields (address reduced to letters, digits and
        # basic punctuation). A rejection creates nothing, so trying again is safe. The carrier
        # is the owner's rule and is never dropped.
        attempts = [
            {**base, "notes": f"Pedido Shopify {number} - TuyOS"},
            {**base, "dir": _address_basic(_plain_text(request.address))},
        ]
        rejections: list[str] = []
        for args in attempts:
            try:
                result = await self._call("create_order", args)
            except DropiRejected as exc:
                funds, minimum = no_funds_minimum(exc.detail or str(exc))
                if funds:
                    raise DropiNoFunds(f"Dropi sin saldo en la wallet: {exc}",
                                       detail=exc.detail, minimum=minimum) from exc
                rejections.append(exc.detail or str(exc))
                continue
            data = result.data if isinstance(result.data, dict) else {}
            if not result.is_error and data.get("order_id"):
                if rejections:
                    log.warning("dropi mcp create_order: accepted on attempt %s after %s",
                                len(rejections) + 1, rejections)
                return DropiCreated(
                    dropi_id=str(data["order_id"]), status=str(data.get("status") or "")
                )
            detail = _error_detail(result)
            funds, minimum = no_funds_minimum(detail)
            if funds:
                raise DropiNoFunds(f"Dropi sin saldo en la wallet: {detail[:120]}",
                                   detail=detail, minimum=minimum)
            rejections.append(detail)
        detail = safe_error(" | ".join(dict.fromkeys(rejections)), 500)
        raise DropiRejected(f"Dropi no creó el pedido: {detail[:120]}", detail=detail)

    async def product_costs(self, wanted: dict[int, str]) -> dict[int, float]:
        """What Dropi charges us per unit (`sale_price` of list_products), cached for 6 hours.

        One search per distinct word; the catalog search is literal, so an id the word does not
        reach is simply missing from the result (the caller reports it, it never guesses).
        Raises: DropiRejected when list_products answers with an error.
        """
        now = time.monotonic()
        costs = _cached_costs(set(wanted), now)
        for word in sorted({w for i, w in wanted.items() if i not in costs and w}):
            result = await self._call("list_products", {"search": word, "page_size": 100})
            if result.is_error:
                detail = _error_detail(result)
                raise DropiRejected(f"list_products: {detail[:120]}", detail=detail)
            for row in _rows(result.data, "items"):
                try:
                    pid, price = int(row["id"]), _num(row.get("sale_price"))
                except (KeyError, TypeError, ValueError):
                    continue
                if pid in wanted and price is not None:
                    costs[pid] = price
                    _COST_CACHE[pid] = (price, now)
        return costs

    async def product_stock(self, wanted: dict[int, str]):
        """The supplier's stock per product and variation (`list_products` with get_stock).

        One search per distinct word, up to 3 pages of 100 (`start_data` is the row offset), and
        it stops early once every wanted id of that word was seen. A VARIABLE product's own
        `stock` is 0, so its total is the sum of its variations. Ids Dropi never lists are
        absent. Raises: DropiRejected when list_products answers with an error.
        """
        from app.services.dropi import ProductStock

        found: dict[int, ProductStock] = {}
        for word in sorted({w for w in wanted.values() if w}):
            ids = {i for i, w in wanted.items() if w == word}
            for page in range(STOCK_PAGES):
                args = {"search": word, "page_size": STOCK_PAGE_SIZE, "get_stock": True}
                if page:
                    args["start_data"] = page * STOCK_PAGE_SIZE
                result = await self._call("list_products", args)
                if result.is_error:
                    detail = _error_detail(result)
                    raise DropiRejected(f"list_products: {detail[:120]}", detail=detail)
                rows = _rows(result.data, "items")
                for row in rows:
                    try:
                        pid = int(row["id"])
                    except (KeyError, TypeError, ValueError):
                        continue
                    if pid in ids:
                        found[pid] = _product_stock(pid, row)
                if len(rows) < STOCK_PAGE_SIZE or ids <= set(found):
                    break
        return found

    # --- risk -----------------------------------------------------------------------------

    async def fingerprint(self, phone: str):
        """Dropi's buyer profile for rule R3.

        Returns: None when Dropi has no history for the phone ("no data" is not "bad buyer").
        Raises: DropiError when the call fails, so risk.assess can warn that R3 was not verified.
        """
        from app.services.dropi import Fingerprint
        try:
            result = await self._call("get_customer_fingerprint_profile", {"phone": _digits(phone)})
        except DropiError as exc:
            log.warning("dropi mcp fingerprint: %s", exc)
            raise
        data = result.data
        if result.is_error:
            detail = _error_detail(result)
            raise DropiRejected(f"get_customer_fingerprint_profile: {detail[:120]}", detail=detail)
        if not isinstance(data, dict):
            return None
        delivery, returns = (
            _num(data.get("delivery_probability")),
            _num(data.get("return_probability")),
        )
        if delivery is None and returns is None:  # "No se encontró huella ..."
            return None
        return Fingerprint(
            delivery_probability=int(delivery or 0),
            return_probability=int(returns or 0),
            risk_label=str(data.get("risk_label") or ""),
        )

    # --- freight --------------------------------------------------------------------------

    async def _resolve_city(
        self, city: str, department: str, result: McpToolResult | None = None
    ) -> dict[str, Any] | None:
        """Pick Dropi's city for `city`: exact name first, then the one in `department`.

        Returns: the city row, or None when search_cities found nothing.
        """
        if result is None:
            result = await self._call("search_cities", {"name": city})
        cities = _rows(result.data)
        exact = [c for c in cities if _fold(c.get("name", "")) == _fold(city)] or cities
        if len(exact) > 1 and department:
            departments = await self._call("list_departments", {})
            wanted = next(
                (
                    d.get("id")
                    for d in _rows(departments.data, "departments")
                    if _fold(d.get("name", "")) == _fold(department)
                ),
                None,
            )
            matching = [c for c in exact if wanted is not None and c.get("department_id") == wanted]
            exact = matching or exact
        return exact[0] if exact else None

    async def _department_name(self, department_id: Any) -> str | None:
        if department_id is None:
            return None
        result = await self._call("list_departments", {})
        return next(
            (
                str(d["name"])
                for d in _rows(result.data, "departments")
                if d.get("id") == department_id and d.get("name")
            ),
            None,
        )

    async def _carrier_ids(self) -> dict[str, int]:
        try:
            result = await self._call("list_carriers", {})
        except Exception:
            return {}
        ids: dict[str, int] = {}
        for row in _rows(result.data, "carriers"):
            name, ident = row.get("name") or row.get("carrier"), row.get("id")
            if name and isinstance(ident, int):
                ids[_fold(name)] = ident
        return ids

    async def quote_shipping(self, city: str, department: str, products: list[dict]):
        """Carrier quotes for a destination (freight plus insurance), cash on delivery.

        Returns: [] when no carrier covers the city or none returned a price.
        Raises: DropiRejected when Dropi answers with an error: a failed quote is not "no coverage".
        """
        from app.services.dropi import CarrierQuote, QuoteList

        target = None
        for name in _city_candidates(city, department):
            found = await self._call("search_cities", {"name": name})
            if found.is_error:
                detail = _error_detail(found)
                raise DropiRejected(f"search_cities: {detail[:120]}", detail=detail)
            target = await self._resolve_city(name, department, found)
            if target is not None:
                break
        if target is None:
            unknown = QuoteList()
            unknown.city_found = False
            return unknown
        dropi_city = str(target.get("name") or "")
        result = await self._call(
            "quote_shipping",
            {
                "destination_city": {
                    "id": target.get("id"),
                    "dane_code": str(target.get("cod_dane") or ""),
                    "zip_code": str(target.get("zip_code")) if target.get("zip_code") else None,
                },
                "products": [_quote_line(p) for p in products],
                "cash_on_delivery": True,
            },
        )
        if result.is_error or not (
            isinstance(result.data, dict) and ("carriers" in result.data or "items" in result.data)
        ):
            detail = _error_detail(result)
            raise DropiRejected(f"quote_shipping: {detail[:120]}", detail=detail)
        rows = _rows(result.data, "carriers")
        usable = [
            r for r in rows if not r.get("error") and _num(r.get("shipping_cost")) is not None
        ]
        if not usable:
            empty = QuoteList()
            empty.dropi_city = dropi_city
            return empty
        ids = await self._carrier_ids()
        quotes = QuoteList(
            CarrierQuote(
                carrier=str(r["carrier"]),
                cost=float(_num(r["shipping_cost"]) or 0) + (_num(r.get("insurance")) or 0),
                carrier_id=ids.get(_fold(r["carrier"])),
                trajectory=str(r.get("trajectory") or ""),
            )
            for r in usable
        )
        quotes.dropi_city = dropi_city
        return quotes


COST_CACHE_SECONDS = 6 * 3600
_COST_CACHE: dict[int, tuple[float, float]] = {}  # product id -> (cost, fetched at)


def _cached_costs(ids: set[int], now: float) -> dict[int, float]:
    return {
        i: _COST_CACHE[i][0]
        for i in ids
        if i in _COST_CACHE and now - _COST_CACHE[i][1] < COST_CACHE_SECONDS
    }


def _quote_line(p: dict) -> dict:
    """quote_shipping product: VARIABLE with its variation when the product has sizes/colors."""
    line = {"id": int(p["id"]), "type": "SIMPLE", "quantity": int(p["quantity"]),
            "price": int(p["price"])}
    if p.get("variation_id"):
        line["type"] = "VARIABLE"
        line["variation_id"] = int(p["variation_id"])
    return line


_CITY_NOISE = re.compile(r"\b(?:d\.?\s*c\.?|distrito capital|municipio de|ciudad de)\b", re.I)


def _city_candidates(city: str, department: str) -> list[str]:
    """Names to try with search_cities, as typed first: "Cali Valle" -> "Cali",
    "Bogotá D.C." -> "Bogota", "Medellín, Antioquia" -> "Medellin". Only the first that Dropi
    knows is used, so a clean name costs a single call."""
    raw = re.sub(r"\s+", " ", str(city or "")).strip()
    plain = _plain_text(raw)
    dept = _plain_text(department or "").lower()
    cleaned = _CITY_NOISE.sub(" ", plain)
    if dept:
        cleaned = re.sub(rf"\b{re.escape(dept)}\b", " ", cleaned, flags=re.I)
    cleaned = re.split(r"[,(/-]", cleaned)[0]
    cleaned = re.sub(r"[^A-Za-z0-9 ]", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    dept_words = {w for w in re.findall(r"[a-z]+", dept) if len(w) > 3}
    words = cleaned.split()
    while len(words) > 1 and words[-1].lower() in dept_words:  # "Cali Valle" -> "Cali"
        words.pop()
    cleaned = " ".join(words)
    out: list[str] = []
    for name in (raw, plain, cleaned):
        if name and len(name) >= 3 and name.lower() not in {o.lower() for o in out}:
            out.append(name)
    return out


def _plain_text(text: str) -> str:
    """Accents and symbols out (Dropi's core rejects some of them), case kept: "Martínez" ->
    "Martinez", "ñ" -> "n", "N°" -> "N"."""
    import unicodedata

    base = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", base).strip()


def _address_basic(text: str) -> str:
    """Only letters, digits, spaces and # - . , / (the last attempt at an address Dropi takes)."""
    return re.sub(r"\s+", " ", re.sub(r"[^A-Za-z0-9 #\-.,/]", " ", text)).strip()


def _order_line(p: dict) -> dict:
    line = {"id": int(p["id"]), "price": int(p["price"]), "quantity": int(p["quantity"])}
    if p.get("variation_id"):
        line["variation_id"] = int(p["variation_id"])
    return line
