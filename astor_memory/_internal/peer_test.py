"""One click that says where a peer search got to.

The peer panel shows theory: is the trust high enough, is there an
endpoint. The operator reports "I cannot search them", and then four
gates have to be checked one at a time by hand -- the address, the
connection, the signature, the authorization.

This runs the real search path instead of a ping, because a port that
answers is not a peer that answers: the signature and the
authorization still have to pass. The result is one stage name that
says which gate stopped it.

The address is never taken from the caller. The endpoint comes from
the peer row in the database, so there is no "connect to this URL"
input and therefore no SSRF to defend against. Redirects are not
followed either, and the timeout is short.

The query carries a unique token, so "matched nothing" can be told
apart from "did not arrive": a broad query would match something by
accident and make a broken link look alive.
"""
from __future__ import annotations

import json
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

# The receiver recognises this prefix and leaves the statistics alone.
# It does NOT get out of the rate limit -- a peer that lets tests
# through without counting them can be used to hammer it for free.
TEST_QUERY_PREFIX = "__peertest__"

DEFAULT_TIMEOUT = 3.0
MAX_PER_PEER_PER_MINUTE = 6


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is a way to make us connect somewhere else."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _hits(peer_id: str) -> list[float]:
    return _HITS.setdefault(peer_id, [])


_HITS: dict[str, list[float]] = {}


def _budget_left(peer_id: str) -> bool:
    """Is there room to probe this peer at all? Does not consume."""
    now = time.time()
    return len([t for t in _hits(peer_id) if t > now - 60]) < \
        MAX_PER_PEER_PER_MINUTE


def _charge(peer_id: str) -> bool:
    """Spend one probe. False means the budget ran out.

    Charged per request sent, not per test: a peer with three addresses
    costs three probes when none of them answer, and a test that walked
    every address for the price of one would be a free way to hammer a
    peer -- the thing this limiter exists to prevent.
    """
    now = time.time()
    hits = [t for t in _hits(peer_id) if t > now - 60]
    if len(hits) >= MAX_PER_PEER_PER_MINUTE:
        _HITS[peer_id] = hits
        return False
    hits.append(now)
    _HITS[peer_id] = hits
    return True


def _stage_from_error(code: str) -> tuple[str, str]:
    """Map the peer's refusal to a stage the operator can act on."""
    code = (code or "").lower()
    if code in ("bad_signature", "invalid_request", "bad_req_encoding",
                "missing_field"):
        return ("sign", "签名格式不对 —— 对方版本可能不兼容")
    if code in ("search_not_allowed",):
        return ("authorize", "对方还没允许你搜它（要在对方那侧打勾）")
    if code in ("trust_below_threshold",):
        return ("trust", "信任度不够")
    if code in ("unknown_peer", "peer_blacklisted"):
        return ("authorize", "对方那边还没有这条 peer 记录")
    if code in ("peer_rate_limit_exceeded",):
        return ("authorize", "对方那侧的搜索额度用完了")
    return ("connect", f"对方返回 {code}")


def _test_query() -> str:
    """A query that cannot match anything by accident."""
    return f"{TEST_QUERY_PREFIX}{secrets.token_hex(8)}"


def test_peer(peer_id: str, mode: str = "direct",
              astor_dir: str | None = None,
              timeout: float = DEFAULT_TIMEOUT) -> dict[str, Any]:
    """Run a real search against one peer and say where it got to."""
    from .peer_relationships import get_peer, _read_connect_mode
    from .peer_identity import get_identity, init_identity

    started = time.time()
    out: dict[str, Any] = {
        "ok": False, "stage": "connect", "error": None, "detail": "",
        "latency_ms": 0, "relay_online": None, "peer_online": None,
        "mode": mode,
    }

    row = get_peer(peer_id, astor_dir=astor_dir)
    if not row:
        out["detail"] = f"没有这个 peer: {peer_id}"
        out["error"] = "unknown_peer"
        out["latency_ms"] = int((time.time() - started) * 1000)
        return out

    if not _budget_left(peer_id):
        out["stage"] = "connect"
        out["error"] = "rate_limited"
        out["detail"] = f"这个 peer 一分钟最多测 {MAX_PER_PEER_PER_MINUTE} 次"
        out["latency_ms"] = int((time.time() - started) * 1000)
        return out

    # the mode picks which set of addresses on the peer row to use; it
    # never supplies an address of its own
    if mode == "relay":
        result = _test_via_relay(row, timeout=timeout)
    else:
        result = _test_direct(row, timeout=timeout, peer_id=peer_id)

    out.update(result)
    out["latency_ms"] = int((time.time() - started) * 1000)
    out["mode"] = mode
    return out


def _test_direct(row: dict, timeout: float,
                 peer_id: str | None = None) -> dict:
    """The direct path: a signed search request to the peer's endpoint."""
    from .peer_identity import get_identity, init_identity
    from .peer_search import _endpoints_for, build_search_request

    endpoints = _endpoints_for(row)
    if not endpoints:
        return {"stage": "connect", "error": "no_endpoint",
                "detail": "这个 peer 没有可用的地址", "ok": False}
    try:
        ident = get_identity() or init_identity()
    except Exception as exc:
        return {"stage": "sign", "error": "no_identity",
                "detail": f"本机没有身份: {exc}", "ok": False}

    def _url(endpoint: str, include_nonce: bool) -> str:
        request = build_search_request(
            query=_test_query(),
            requestor_peer_id=ident["peer_id"],
            requestor_pubkey=ident["public_key"],
            requestor_private_key=ident["private_key"],
            limit=1,
            include_nonce=include_nonce,
        )
        return endpoint + "/v1/peer/public_search?req=" + urllib.parse.quote(
            request.to_query_string())

    def _send(url: str, endpoint: str):
        req = urllib.request.Request(url, headers={
            "Accept": "application/json",
            "User-Agent": "astor-memory/peer-test",
        }, method="GET")
        try:
            with _OPENER.open(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8")), None
        except urllib.error.HTTPError as exc:
            # The node answered with a refusal. A different address points
            # at the same node, so the caller stops instead of trying the
            # next one -- the same rule the dispatch path uses.
            raw = exc.read().decode("utf-8", "replace")
            try:
                err = json.loads(raw)
            except Exception:
                err = {"error": f"http_{exc.code}"}
            err.setdefault("detail", f"HTTP {exc.code}")
            err["http_status"] = exc.code
            return None, err
        except Exception as exc:
            # No HTTP answer at all (timeout / DNS / connection refused):
            # this address did not deliver, but the next one might.
            return None, {"error": "unreachable",
                          "detail": f"连不上 {endpoint}: {exc}"}

    # Try every address in order, not just the primary. The dispatcher
    # already does this for real searches; the test used to probe only
    # endpoints[0], so a flaky or off-network primary read as
    # "unreachable" while the public alternate would have answered.
    body, err = None, {"error": "unreachable", "detail": "没有可用的地址"}
    for endpoint in endpoints:
        if peer_id is not None and not _charge(peer_id):
            # Walking every address must cost what it sends, or a peer
            # with three dead addresses is three free probes per click.
            return {"stage": "connect", "error": "rate_limited",
                    "detail": f"这个 peer 一分钟最多测 "
                              f"{MAX_PER_PEER_PER_MINUTE} 次", "ok": False}
        body, err = _send(_url(endpoint, True), endpoint)
        if err is not None and err.get("error") == "bad_signature":
            # A peer older than v1.17.64 rebuilds the signed payload
            # without the nonce, so it cannot verify a six-part
            # signature. Retry in the legacy five-part form on the same
            # address -- that is the form it verifies.
            if peer_id is not None and not _charge(peer_id):
                return {"stage": "connect", "error": "rate_limited",
                        "detail": f"这个 peer 一分钟最多测 "
                                  f"{MAX_PER_PEER_PER_MINUTE} 次",
                        "ok": False}
            body, err = _send(_url(endpoint, False), endpoint)
        if err is None:
            break
        if err.get("error") == "unreachable":
            continue
        status = err.get("http_status")
        if status is not None and status >= 500:
            # A proxy in front of the peer could not reach the origin.
            # Not a refusal -- the next address may be the one that works.
            continue
        break
    if err is not None:
        code = err.get("error") or "unknown"
        if code == "unreachable":
            return {"stage": "connect", "error": code,
                    "detail": err.get("detail", ""), "ok": False}
        stage, detail = _stage_from_error(code)
        return {"stage": stage, "error": code, "detail": detail, "ok": False}

    err = body.get("error")
    if err:
        stage, detail = _stage_from_error(err)
        return {"stage": stage, "error": err, "detail": detail, "ok": False}
    results = body.get("results") or []
    if not results:
        return {"stage": "match", "error": None,
                "detail": "通了 —— 只是没匹配到（不是故障）", "ok": True}
    return {"stage": "ok", "error": None,
            "detail": f"{len(results)} 条结果", "ok": True}


def _test_via_relay(row: dict, timeout: float) -> dict:
    """The relay path: the same search, sealed, through the relay."""
    from .peer_relationships import _read_x25519_public_key
    from .relay_client import lookup, read_config
    from .relay_node import send_search_via_relay
    from .peer_identity import get_identity, init_identity
    from .peer_search import build_search_request

    relay_url = (row.get("endpoint") or "").rstrip("/")
    if not relay_url:
        return {"stage": "connect", "error": "no_endpoint",
                "detail": "这个 peer 没有 relay 地址", "ok": False}

    peer_id = row.get("peer_id")
    if peer_id is not None and not _charge(peer_id):
        # One address on this path, so one probe -- but it still has to
        # cost something, or relay mode is an unmetered way in.
        return {"stage": "connect", "error": "rate_limited",
                "detail": f"这个 peer 一分钟最多测 "
                          f"{MAX_PER_PEER_PER_MINUTE} 次", "ok": False}

    try:
        ident = get_identity() or init_identity()
    except Exception as exc:
        return {"stage": "sign", "error": "no_identity",
                "detail": f"本机没有身份: {exc}", "ok": False}

    from .relay_crypto import key_id_for
    my_key = key_id_for(ident["public_key"])
    online = lookup(relay_url, my_key).get("found")
    if not online:
        return {"stage": "connect", "error": "relay_unreachable",
                "detail": f"relay 上没有本机: {relay_url}", "ok": False,
                "relay_online": False}

    request = build_search_request(
        query=_test_query(),
        requestor_peer_id=ident["peer_id"],
        requestor_pubkey=ident["public_key"],
        requestor_private_key=ident["private_key"],
        limit=1,
    )
    answer = send_search_via_relay(relay_url, row, request, timeout=timeout)
    if answer.get("error"):
        code = answer.get("error")
        if code in ("no_encryption_key", "relay_timeout"):
            return {"stage": "connect", "error": code,
                    "detail": answer.get("detail", ""), "ok": False,
                    "relay_online": True}
        stage, detail = _stage_from_error(code)
        return {"stage": stage, "error": code, "detail": detail, "ok": False,
                "relay_online": True}
    results = answer.get("results") or []
    if not results:
        return {"stage": "match", "error": None,
                "detail": "通了 —— 只是没匹配到（不是故障）", "ok": True,
                "relay_online": True}
    return {"stage": "ok", "error": None, "detail": f"{len(results)} 条结果",
            "ok": True, "relay_online": True}


def test_query_prefix() -> str:
    return TEST_QUERY_PREFIX
