#!/usr/bin/env python3
"""Public Hivemind search via the anon-granted ``hivemind_public_search`` RPC.

This is the client for the RPC added by ``schema/041_hivemind_public_search.sql``
(issue banodoco/hivemind#3).  One call:

    POST {endpoint}/rpc/hivemind_public_search
    {"p_query": "...", "p_limit": 10, "p_kinds": [...], "p_channels": [...], "p_since": ...}

The server returns a snippet-only envelope (``left(body|content|answer, 280)``,
never a raw payload, limit <= 20, 2s statement backstop).

Why a dedicated client
----------------------
The RPC keeps three outcomes *distinct*, and this module is the only thing
that has to:

    ok               — a JSON envelope with ``results`` (possibly empty).
    surface_missing  — the search surface does not exist in this deployment
                       (schema unapplied): SQLSTATE ``42P01``/``42883``/
                       ``42703``/``3F000``, or PostgREST ``PGRST202`` when the
                       function itself is absent.
    timeout          — the query exceeded the backend statement budget:
                       SQLSTATE ``57014``, HTTP ``504``, or a client-side read
                       timeout.

A legitimate **0-hit** is ``ok`` with ``results == []`` — NOT an error, and
never conflated with the two failure modes above (issue #3 amendment ``P2``).

The RPC also *reports* the same taxonomy inside a 200 body as
``{"error": {"kind": "surface_missing"|"timeout", ...}}`` (its 2s backstop is
caught server-side); both surfaces are handled here.

Read-only: no writes, no secrets printed.  ``--dry-run`` prints the request
without issuing it.
"""

from __future__ import annotations

import argparse
import socket
import sys
import urllib.error
from dataclasses import dataclass, field
from typing import Any

# -- dual-import guard (T5 pattern) -------------------------------------------
try:
    from .._common import (
        http_error_body,
        output_json,
        postgrest_rpc,
        resolve_anon_key,
        resolve_endpoint,
        sqlstate_from_http_error,
    )
except ImportError:
    import os as _os

    _HERE = _os.path.dirname(_os.path.abspath(__file__))
    _EXECUTORS = _os.path.dirname(_HERE)
    sys.path.insert(0, _EXECUTORS)
    from _common import (  # type: ignore[import-not-found]
        http_error_body,
        output_json,
        postgrest_rpc,
        resolve_anon_key,
        resolve_endpoint,
        sqlstate_from_http_error,
    )

RPC_NAME = "hivemind_public_search"

# ---------------------------------------------------------------------------
# Failure taxonomy (issue #3 amendment ``P2``)
# ---------------------------------------------------------------------------

STATUS_OK = "ok"
STATUS_SURFACE_MISSING = "surface_missing"
STATUS_TIMEOUT = "timeout"
STATUS_ERROR = "error"

# Missing search surface: relation/function/column absent, or bad schema.
_SURFACE_MISSING_SQLSTATES = frozenset(
    {"42P01", "42883", "42703", "3F000"}  # undefined_table/function/column, invalid_schema_name
)
_PGRST_FUNCTION_NOT_FOUND = "PGRST202"  # PostgREST: "Could not find the function"
_PGRST_TABLE_NOT_FOUND = "PGRST205"  # PostgREST: schema cache miss for a relation

_SQLSTATE_STATEMENT_TIMEOUT = "57014"
_HTTP_GATEWAY_TIMEOUT = 504

_SURFACE_MISSING_MESSAGE = (
    "search surface not deployed (schema unapplied): the public search "
    "relations/function do not exist in this database"
)
_TIMEOUT_MESSAGE = "query timed out (statement/read budget exceeded) — not an empty result"


@dataclass(frozen=True)
class PublicSearchResult:
    """Outcome of one ``hivemind_public_search`` call.

    ``status`` is one of :data:`STATUS_OK`, :data:`STATUS_SURFACE_MISSING`,
    :data:`STATUS_TIMEOUT`, :data:`STATUS_ERROR`.  Only ``ok`` may carry an
    empty ``results`` list meaning "genuine 0 hits".
    """

    status: str
    results: list[dict[str, Any]] = field(default_factory=list)
    count: int | None = None
    meta: dict[str, Any] = field(default_factory=dict)
    error: dict[str, Any] | None = None

    @property
    def ok(self) -> bool:
        return self.status == STATUS_OK

    def to_envelope(self) -> dict[str, Any]:
        """The JSON contract printed by the CLI."""
        envelope: dict[str, Any] = {
            "engine": "rpc",
            "rpc": RPC_NAME,
            "status": self.status,
            "results": self.results,
            "count": self.count,
        }
        if self.meta:
            envelope["meta"] = self.meta
        if self.error is not None:
            envelope["error"] = self.error
        return envelope


def _failure(status: str, message: str, *, sqlstate: str | None = None, http_status: int | None = None) -> PublicSearchResult:
    error: dict[str, Any] = {"kind": status, "message": message}
    if sqlstate:
        error["sqlstate"] = sqlstate
    if http_status is not None:
        error["http_status"] = http_status
    return PublicSearchResult(status=status, results=[], count=None, meta={}, error=error)


def classify_transport_failure(
    exc: BaseException,
) -> tuple[str, str, dict[str, Any]]:
    """Map a transport exception to ``(status, message, extras)``.

    The taxonomy is exhaustive and total — every exception maps to exactly one
    of ``surface_missing`` / ``timeout`` / ``error``, so no failure can be
    silently reported as a (possibly-empty) success.
    """
    if isinstance(exc, urllib.error.HTTPError):
        state = sqlstate_from_http_error(exc)
        body = http_error_body(exc)
        extras: dict[str, Any] = {"sqlstate": state} if state else {}
        extras["http_status"] = exc.code
        if state in _SURFACE_MISSING_SQLSTATES or _PGRST_FUNCTION_NOT_FOUND in body or _PGRST_TABLE_NOT_FOUND in body:
            return STATUS_SURFACE_MISSING, _SURFACE_MISSING_MESSAGE, extras
        if state == _SQLSTATE_STATEMENT_TIMEOUT or exc.code == _HTTP_GATEWAY_TIMEOUT:
            return STATUS_TIMEOUT, _TIMEOUT_MESSAGE, extras
        if "canceling statement due to statement timeout" in body:
            return STATUS_TIMEOUT, _TIMEOUT_MESSAGE, extras
        return STATUS_ERROR, f"HTTP {exc.code} {exc.reason}", extras
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return STATUS_TIMEOUT, _TIMEOUT_MESSAGE, {"exc": type(exc).__name__}
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", None)
        if isinstance(reason, (socket.timeout, TimeoutError)):
            return STATUS_TIMEOUT, _TIMEOUT_MESSAGE, {"exc": type(exc).__name__}
        return STATUS_ERROR, f"url error: {type(reason).__name__}: {reason}", {"exc": type(exc).__name__}
    return STATUS_ERROR, f"{type(exc).__name__}: {exc}", {"exc": type(exc).__name__}


def _result_from_envelope(body: Any) -> PublicSearchResult:
    """Interpret a decoded RPC body (PostgREST returns the ``jsonb`` directly)."""
    if not isinstance(body, dict):
        return _failure(STATUS_ERROR, f"unexpected RPC response shape: {type(body).__name__}")
    reported = body.get("error")
    if isinstance(reported, dict):
        kind = str(reported.get("kind") or "")
        if kind == STATUS_SURFACE_MISSING:
            return _failure(STATUS_SURFACE_MISSING, str(reported.get("message") or _SURFACE_MISSING_MESSAGE),
                            sqlstate=reported.get("sqlstate"))
        if kind == STATUS_TIMEOUT:
            return _failure(STATUS_TIMEOUT, str(reported.get("message") or _TIMEOUT_MESSAGE),
                            sqlstate=reported.get("sqlstate"))
        return _failure(STATUS_ERROR, str(reported.get("message") or "RPC reported an error"))
    raw_results = body.get("results")
    if raw_results is None:
        return _failure(STATUS_ERROR, "RPC response has neither 'results' nor 'error'")
    if not isinstance(raw_results, list):
        return _failure(STATUS_ERROR, f"'results' is not a list: {type(raw_results).__name__}")
    results = [item for item in raw_results if isinstance(item, dict)]
    count = body.get("count")
    return PublicSearchResult(
        status=STATUS_OK,
        results=results,
        count=count if isinstance(count, int) else len(results),
        meta=body.get("meta") if isinstance(body.get("meta"), dict) else {},
        error=None,
    )


def build_payload(
    query: str,
    *,
    limit: int = 10,
    kinds: list[str] | None = None,
    channels: list[str] | None = None,
    since: str | None = None,
) -> dict[str, Any]:
    """Named arguments for ``hivemind_public_search`` (only non-empty filters)."""
    payload: dict[str, Any] = {"p_query": query, "p_limit": int(limit)}
    if kinds:
        payload["p_kinds"] = list(kinds)
    if channels:
        payload["p_channels"] = list(channels)
    if since:
        payload["p_since"] = since
    return payload


def public_search(
    query: str,
    *,
    limit: int = 10,
    kinds: list[str] | None = None,
    channels: list[str] | None = None,
    since: str | None = None,
    endpoint: str | None = None,
    anon_key: str | None = None,
    timeout: float = 20.0,
) -> PublicSearchResult:
    """Call ``hivemind_public_search`` and return a classified result.

    Never raises for a transport/API failure — the failure is returned as a
    non-``ok`` :class:`PublicSearchResult` so callers cannot mistake it for a
    0-hit result.
    """
    payload = build_payload(query, limit=limit, kinds=kinds, channels=channels, since=since)
    try:
        body = postgrest_rpc(RPC_NAME, payload, endpoint=endpoint, anon_key=anon_key, timeout=timeout)
    except BaseException as exc:  # noqa: BLE001 — classify every failure, never swallow
        status, message, extras = classify_transport_failure(exc)
        return _failure(
            status,
            message,
            sqlstate=extras.get("sqlstate"),
            http_status=extras.get("http_status"),
        )
    return _result_from_envelope(body)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hivemind.public_search",
        description=(
            "Search Hivemind through the anon-granted hivemind_public_search RPC "
            "(snippet-only; reports surface_missing / timeout / 0-hit distinctly)."
        ),
    )
    parser.add_argument("--query", required=True, help="Search query string (1..200 chars).")
    parser.add_argument("--kinds", help="Comma-separated kinds (message,workflow,distillation,resource,...).")
    parser.add_argument("--channels", help="Comma-separated Discord channel names.")
    parser.add_argument("--since", help="ISO-8601 lower bound.")
    parser.add_argument("--limit", type=int, default=10, help="Max results (server clamps to 20; default: 10).")
    parser.add_argument("--timeout", type=float, default=20.0, help="Client read timeout in seconds.")
    parser.add_argument("--out", help="Write JSON output to this file instead of stdout.")
    parser.add_argument(
        "--dry-run", action="store_true", help="Print the request envelope without issuing it."
    )
    return parser


def _split(value: str | None) -> list[str] | None:
    if not value:
        return None
    return [item.strip() for item in value.split(",") if item.strip()]


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    payload = build_payload(
        args.query,
        limit=args.limit,
        kinds=_split(args.kinds),
        channels=_split(args.channels),
        since=args.since,
    )
    if args.dry_run:
        output_json(
            {
                "dry_run": True,
                "engine": "rpc",
                "rpc": RPC_NAME,
                "endpoint": f"{resolve_endpoint()}/rpc/{RPC_NAME}",
                "payload": payload,
            },
            args.out,
        )
        return 0

    result = public_search(
        args.query,
        limit=args.limit,
        kinds=_split(args.kinds),
        channels=_split(args.channels),
        since=args.since,
        endpoint=resolve_endpoint(),
        anon_key=resolve_anon_key(),
        timeout=args.timeout,
    )
    output_json(result.to_envelope(), args.out)
    return 0 if result.ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
