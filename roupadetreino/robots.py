"""robots.txt rules as the standard (RFC 9309) defines them.

Python's urllib.robotparser ignores the "*" and "$" wildcards, so a rule such
as "Disallow: /*buy=*" was read as allowing everything. This parser:

- picks the groups for our user agent (by its name before "/", ignoring case),
  or the "*" groups when none names us;
- applies the longest matching rule, with Allow winning a tie;
- understands "*" (any characters) and "$" (end of the URL);
- also reads Crawl-delay, which is not in the standard but is honoured here.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import quote, unquote, urlsplit


@dataclass
class _Group:
    agents: list[str] = field(default_factory=list)
    rules: list[tuple[bool, str]] = field(default_factory=list)   # (allow, path pattern)
    crawl_delay: float | None = None


class RobotsRules:
    def __init__(self, groups: list[_Group] | None = None, allow_all: bool = False,
                 disallow_all: bool = False) -> None:
        self._groups = groups or []
        self.allow_all = allow_all
        self.disallow_all = disallow_all

    @classmethod
    def parse(cls, text: str) -> RobotsRules:
        groups: list[_Group] = []
        current: _Group | None = None
        in_agent_lines = False
        for raw_line in text.splitlines():
            line = raw_line.split("#", 1)[0].strip()
            if ":" not in line:
                continue
            key, value = (part.strip() for part in line.split(":", 1))
            key = key.lower()
            if key == "user-agent":
                if current is None or not in_agent_lines:
                    current = _Group()
                    groups.append(current)
                current.agents.append(value.lower())
                in_agent_lines = True
                continue
            in_agent_lines = False
            if current is None:
                continue          # rules before any User-agent line belong to no group
            if key in ("allow", "disallow"):
                if value:         # an empty Disallow allows everything: no rule needed
                    current.rules.append((key == "allow", _normalise(value)))
            elif key == "crawl-delay":
                try:
                    current.crawl_delay = float(value)
                except ValueError:
                    pass
        return cls(groups)

    def can_fetch(self, user_agent: str, url: str) -> bool:
        if self.disallow_all:
            return False
        if self.allow_all:
            return True
        parts = urlsplit(url)
        path = _normalise((parts.path or "/") + (f"?{parts.query}" if parts.query else ""))
        best: tuple[int, bool] | None = None      # (length of the matching rule, allow)
        for allow, pattern in self._rules_for(user_agent):
            if _matches(pattern, path):
                candidate = (len(pattern), allow)
                if best is None or candidate > best:   # longer wins; on a tie True (allow) > False
                    best = candidate
        return True if best is None else best[1]

    def crawl_delay(self, user_agent: str) -> float | None:
        delays = [g.crawl_delay for g in self._groups_for(user_agent) if g.crawl_delay is not None]
        return max(delays) if delays else None

    def _groups_for(self, user_agent: str) -> list[_Group]:
        token = user_agent.split("/", 1)[0].strip().lower()
        named = [g for g in self._groups if token in g.agents]
        return named or [g for g in self._groups if "*" in g.agents]

    def _rules_for(self, user_agent: str) -> list[tuple[bool, str]]:
        return [rule for group in self._groups_for(user_agent) for rule in group.rules]


def _normalise(path: str) -> str:
    """Same percent-encoding on both sides, so "/caf%C3%A9" and "/café" compare equal."""
    return quote(unquote(path), safe="/?=&*$%:@!,;+-._~")


def _matches(pattern: str, path: str) -> bool:
    anchored = pattern.endswith("$")
    body = pattern[:-1] if anchored else pattern
    regex = "".join(".*" if ch == "*" else re.escape(ch) for ch in body)
    return re.match(regex + ("$" if anchored else ""), path) is not None
