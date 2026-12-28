"""Pure RFC 9309 robots matching and the project's conservative status policy.

No function performs I/O, caches a response or grants access. A caller must
separately check a current access grant, origin binding, freshness and budget.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlsplit


_TOKEN = re.compile(r"[A-Za-z_-]+\Z")
_HEX = frozenset("0123456789abcdefABCDEF")
_UNRESERVED = frozenset(b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")
_MIN_LIMIT = 500 * 1024


def _normalize(value: str, *, pattern: bool = False) -> str:
    """Decode encoded unreserved ASCII; retain reserved escapes, encode UTF-8.

    Literal * and $ in a URI are encoded to distinguish rule metacharacters.
    Delimiters such as / and ? retain their structural meaning; an escaped /
    must remain distinct from a structural /.
    """
    result = []
    i = 0
    while i < len(value):
        character = value[i]
        if character == "%" and i + 2 < len(value) and all(c in _HEX for c in value[i + 1:i + 3]):
            number = int(value[i + 1:i + 3], 16)
            result.append(chr(number) if number in _UNRESERVED else f"%{number:02X}")
            i += 3
            continue
        if (ord(character) > 126 or ord(character) < 33 or character == "%"
                or (not pattern and character in "*$")
                or (pattern and character == "$" and i != len(value) - 1)):
            result.extend(f"%{byte:02X}" for byte in character.encode("utf-8"))
        else:
            result.append(character)
        i += 1
    return "".join(result)


def _matches(pattern: str, target: str) -> bool:
    """Wildcard prefix matching without a backtracking regular expression."""
    terminal = pattern.endswith("$")
    pieces = (pattern[:-1] if terminal else pattern).split("*")
    if not target.startswith(pieces[0]):
        return False
    offset = len(pieces[0])
    if len(pieces) == 1:
        return not terminal or offset == len(target)
    for piece in pieces[1:-1]:
        found = target.find(piece, offset)
        if found < 0:
            return False
        offset = found + len(piece)
    if terminal:
        return target.endswith(pieces[-1]) and len(target) - len(pieces[-1]) >= offset
    return target.find(pieces[-1], offset) >= 0


def _specificity(pattern: str) -> int:
    # Patterns are normalized ASCII. Rank their octet length (not the amount
    # of URI text consumed by '*'), including metacharacters and escapes.
    return len(pattern)


@dataclass(frozen=True, slots=True)
class RobotsRule:
    pattern: str
    allow: bool
    specificity: int


@dataclass(frozen=True, slots=True)
class RobotsPolicy:
    user_agent: str
    rules: tuple[RobotsRule, ...]
    parsed_bytes: int
    truncated: bool = False
    decoding_losses: bool = False

    def allowed(self, url_or_path: str) -> bool:
        if not isinstance(url_or_path, str) or len(url_or_path) > 16384:
            return False
        if url_or_path.startswith("/"):
            target = url_or_path.split("#", 1)[0]
        else:
            try:
                parts = urlsplit(url_or_path)
            except ValueError:
                return False
            has_query = "?" in url_or_path.split("#", 1)[0]
            target = (parts.path or "/") + ("?" + parts.query if has_query else "")
        normalized = _normalize(target)
        if normalized == "/robots.txt":
            return True
        matches = [rule for rule in self.rules if _matches(rule.pattern, normalized)]
        if not matches:
            return True
        # Equivalent allow/disallow rules prefer Allow, as RFC 9309 recommends.
        return max(matches, key=lambda rule: (rule.specificity, rule.allow)).allow


def parse_robots(body: bytes, user_agent: str, *, max_bytes: int = _MIN_LIMIT) -> RobotsPolicy:
    """Parse exact product-token groups (case insensitive), merging duplicates.

    A parsing bound is at least 500 KiB. Overflow is exposed to the coordinator,
    which must not treat an incomplete fetch/parse as an unrestricted grant.
    Invalid lines are ignored while valid rules continue to be used.
    """
    if not isinstance(body, bytes):
        raise TypeError("robots payload must be bytes")
    if not isinstance(user_agent, str) or not _TOKEN.fullmatch(user_agent):
        raise ValueError("robots user agent must be an RFC 9309 product token")
    if type(max_bytes) is not int or max_bytes < _MIN_LIMIT:
        raise ValueError("robots parsing limit must be at least 500 KiB")
    clipped = len(body) > max_bytes
    selected = body[:max_bytes]
    if clipped:
        # A cut directive is not a directive; retain only complete lines.
        boundary = max(selected.rfind(b"\n"), selected.rfind(b"\r"))
        selected = selected[:boundary + 1] if boundary >= 0 else b""
    text = selected.decode("utf-8-sig", errors="replace")
    groups: list[tuple[list[str], list[RobotsRule]]] = []
    agents: list[str] = []
    rules: list[RobotsRule] = []
    seen_rule = False
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip(" \t")
        if not line or ":" not in line:
            continue
        key, value = line.split(":", 1)
        key, value = key.strip(" \t").lower(), value.strip(" \t")
        if key == "user-agent":
            if seen_rule:
                groups.append((agents, rules))
                agents, rules, seen_rule = [], [], False
            if value != "*" and not _TOKEN.fullmatch(value):
                # An invalid new group must not relax the preceding group's
                # valid restrictions by attaching a following Allow to it.
                continue
            agents.append(value.lower())
        elif key in ("allow", "disallow") and agents:
            # Even an empty directive closes the list of group user agents.
            seen_rule = True
            if not value:
                continue
            if (not value.startswith(("/", "*")) or "\ufffd" in value
                    or any(ord(c) < 33 or ord(c) == 127 for c in value)):
                continue
            normalized = _normalize(value, pattern=True)
            rules.append(RobotsRule(normalized, key == "allow", _specificity(normalized)))
        # Other records (including Sitemap) MUST NOT terminate a group.
    if agents:
        groups.append((agents, rules))
    token = user_agent.lower()
    relevant = [rules for agents, rules in groups if token in agents]
    if not relevant:
        relevant = [rules for agents, rules in groups if "*" in agents]
    combined = tuple(dict.fromkeys(rule for rules in relevant for rule in rules))
    return RobotsPolicy(user_agent, combined, len(selected), clipped, "\ufffd" in text)


@dataclass(frozen=True, slots=True)
class RobotsResult:
    state: str
    policy: RobotsPolicy | None
    reason: str

    def allowed(self, url_or_path: str) -> bool:
        if self.state == "NO_RULES":
            return True
        return self.state == "RULES" and self.policy is not None and self.policy.allowed(url_or_path)


def robots_response(status: int | None, body: bytes, user_agent: str, *,
                    complete: bool = True, max_bytes: int = _MIN_LIMIT) -> RobotsResult:
    """Project policy: deny 401/403, no rules only 404/410, fail closed otherwise.

    Redirects, 304 reuse/validators and cache expiry belong to the coordinator.
    NO_RULES is a robots result, never an access grant or source-role decision.
    """
    if status in (401, 403):
        return RobotsResult("DENY", None, "ROBOTS_ACCESS_DENIED")
    if not complete:
        return RobotsResult("UNAVAILABLE", None, "ROBOTS_UNAVAILABLE")
    if status in (404, 410):
        return RobotsResult("NO_RULES", None, "ROBOTS_NOT_PRESENT")
    if status is None or not 200 <= status < 300:
        return RobotsResult("UNAVAILABLE", None, "ROBOTS_UNAVAILABLE")
    policy = parse_robots(body, user_agent, max_bytes=max_bytes)
    if policy.truncated:
        return RobotsResult("UNAVAILABLE", policy, "ROBOTS_PARSE_LIMIT")
    return RobotsResult("RULES", policy, "ROBOTS_PARSED")
