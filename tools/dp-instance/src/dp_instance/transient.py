"""Bounded retries of a read that fails for a moment, as a network or a busy service can.

The temporary failures are a dropped or refused connection, DNS, a TLS handshake, throttling and
server errors. The markers include Git's own words, for dp-instance's own Git network calls; a
component's failed result names its own kind. A write never retries, because running the command
again plans it again. A sign-in to renew never retries either.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Callable

from . import clock

# Seconds to wait before each retry: three retries over about two minutes.
DELAYS = (10, 30, 60)

# HTTP 429 and 5xx, as the engine's tools and Git over HTTPS report them, such as Git's "The
# requested URL returned error: 502".
_STATUS = re.compile(r"(?:status ?code|status|http|returned error)[ =:]*(?:429|5\d\d)\b")
# Microsoft Entra asking to sign in again, which only a person can answer, however it reads.
_SIGN_IN = ("aadsts", "interactionrequired")
_DNS = "DNS resolution failed"
# The host name in a failed lookup, as OpenSSH, curl (Git over HTTPS) and Go print it. A name
# with no dot, such as an SSH host alias Git's ssh didn't find in its configuration, never
# resolves, so it isn't retried.
_LOOKUP = re.compile(
    r"(?:could not resolve hostname |could not resolve host: |lookup )([^\s:'\"]+)"
)
# Go's resolver timing out: `lookup <host> on <server>:53: read udp ...: i/o timeout`, or its
# system resolver's `lookup <host>: i/o timeout`. A dial's own `i/o timeout` is no DNS failure,
# so only one after a host's lookup is.
_LOOKUP_TIMEOUT = re.compile(r"\blookup [a-z0-9.-]+\.[a-z0-9-]+(?: on \S+:\d+)?: .*\bi/o timeout")

# The first kind with a marker in the failure's lowercase text wins. Each kind lists the
# engine's markers, then Git's: curl's, for Git over HTTPS, and OpenSSH's.
_KINDS = (
    (
        _DNS,
        (
            "name resolution",
            "name or service not known",
            "nodename nor servname",
            "getaddrinfo failed",
            "no such host",
            # Go's resolver, when the DNS server answers with an error.
            "server misbehaving",
            "could not resolve host",
            "failed to resolve",
        ),
    ),
    (
        "connection refused",
        (
            "connection refused",
            "failed to establish a new connection",
            "couldn't connect to server",
            "failed to connect to",
        ),
    ),
    (
        "connection dropped",
        (
            "connection reset",
            "connection aborted",
            "connection timed out",
            "read timed out",
            "remote end closed connection",
            "broken pipe",
            "unexpected eof",
            "eof occurred",
            "early eof",
            "connection was reset",
            "operation timed out",
            "transfer closed with outstanding read data remaining",
            "was not closed cleanly",
            "connection was non-properly terminated",
            "connection closed by remote host",
        ),
    ),
    (
        "TLS handshake failed",
        (
            "tls handshake",
            "handshake operation timed out",
            "sslerror",
            "gnutls_handshake() failed",
            "failed to receive handshake",
            "ssl_error_syscall",
        ),
    ),
    (
        "the service was busy",
        (
            "too many requests",
            "throttl",
            "rate limit",
            "retry later",
            "retry after",
            "serverbusy",
            "server busy",
            "service unavailable",
            "serviceunavailable",
            "internal server error",
            "internalservererror",
            "bad gateway",
            "gateway timeout",
            "gatewaytimeout",
        ),
    ),
)


def classify(text: str) -> str | None:
    """The temporary failure ``text`` describes, if it describes one. A DNS failure names the
    host it couldn't resolve, when the text says, so a person can tell which name is missing."""
    # Terraform's error box wraps a line inside `lookup <host>` with its `│` border.
    lowered = " ".join((text or "").lower().replace("│", " ").split())
    if any(marker in lowered for marker in _SIGN_IN):
        return None
    if _LOOKUP_TIMEOUT.search(lowered):
        return _unresolved(lowered)
    for description, markers in _KINDS:
        if any(marker in lowered for marker in markers):
            return _unresolved(lowered) if description == _DNS else description
    if _STATUS.search(lowered):
        return "the service was busy"
    return None


def _unresolved(lowered: str) -> str | None:
    """A DNS failure, naming the host it couldn't resolve when ``lowered`` names one; None when
    that host has no dot, which never resolves."""
    names = _LOOKUP.findall(lowered)
    if any("." not in name for name in names):
        return None
    return f"{_DNS} for {names[0]}" if names else _DNS


# Where each retry's line is also saved, beside the lines the command's screen prints.
_save: Callable[[str], None] | None = None


def save_to(save: Callable[[str], None] | None) -> None:
    """Also save each retry's line with ``save``; a command sets None as it ends."""
    global _save
    _save = save


def show(line: str) -> None:
    """Show a retry's line on stderr, apart from `--json`'s events and, at a terminal, above a
    step's live block."""
    sys.stderr.write(line + "\n")
    sys.stderr.flush()


def say(line: str) -> None:
    """Show a retry's line, and save it with the lines the command's screen prints."""
    show(line)
    if _save is not None:
        _save(line)


def retries(
    found: str | None, retried: int, *, label: str, report: Callable[[str], None] = say
) -> bool:
    """Whether to try again after a failure: it was temporary and retries are left. Before
    returning True it reports the retry in one line and waits."""
    if found is None or retried >= len(DELAYS):
        return False
    delay = DELAYS[retried]
    report(f"{label}: {found}; retrying in {delay}s ({retried + 1} of {len(DELAYS)}).")
    clock.sleep(delay)
    return True


def exhausted(message: str, found: str | None, retried: int) -> str:
    """A failure's message, adding, when the failure looked temporary, that it was retried and
    nothing changed."""
    if found is None:
        return message
    end = "" if message.endswith(".") else "."
    return (
        f"{message}{end} It looked temporary ({found}) and failed again after {retried} retries; "
        "nothing changed."
    )
