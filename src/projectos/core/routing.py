"""Provider routing: weighted round-robin per role, session affinity, rate-limit exclusion.

- Selection is deterministic smooth weighted round-robin; its state is persisted in SQLite
  (`routing:wrr:<role>`), so the distribution holds across runs, projects and restarts.
- Affinity: a run keeps using the provider it first picked for a role (repairs, evaluation).
- Rate limits: a provider reporting a usage/rate limit is excluded until its reported reset
  time (parsed when the message states one; otherwise a conservative default cooldown).
- Only one provider performs a given invocation; nothing is invoked twice for balancing.
"""

from __future__ import annotations

import json
import re
import shutil
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from projectos.config import AgentAssignment
from projectos.core import capabilities
from projectos.exceptions import ProjectOSError
from projectos.storage.sqlite import Store, iso, now

DEFAULT_COOLDOWN = timedelta(minutes=60)
EXECUTABLES = {"codex": "codex", "claude": "claude", "antigravity": "agy", "mock": None}
_MONTHS = {
    m: i + 1
    for i, m in enumerate(
        ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
    )
}


def installed(provider: str) -> bool:
    exe = EXECUTABLES.get(provider)
    return True if exe is None else shutil.which(exe) is not None


def parse_reset(message: str, ref: datetime | None = None) -> datetime | None:
    """Reset time stated by a provider, e.g. Codex "try again at Nov 26th, 2026 1:33 AM"
    (local time) or Claude "resets 12:20am (Europe/Amsterdam)". None if not stated."""
    ref = ref or datetime.now(UTC)
    m = re.search(
        r"(?i)try again at ([A-Za-z]{3})[a-z]* (\d{1,2})(?:st|nd|rd|th)?,? (\d{4}) "
        r"(\d{1,2}):(\d{2}) ?([AP]M)",
        message,
    )
    if m:
        mon, day, year, hh, mm, ap = m.groups()
        hour = int(hh) % 12 + (12 if ap.upper() == "PM" else 0)
        local = datetime(int(year), _MONTHS[mon.lower()[:3]], int(day), hour, int(mm))
        return local.astimezone().astimezone(UTC)
    m = re.search(r"(?i)resets? (?:at )?(\d{1,2})(?::(\d{2}))? ?([ap]m)(?: \(([^)]+)\))?", message)
    if m:
        hh, mm, ap, tz = m.groups()
        hour = int(hh) % 12 + (12 if ap.lower() == "pm" else 0)
        try:
            zone = ZoneInfo(tz) if tz else datetime.now().astimezone().tzinfo
        except Exception:  # unknown zone name → local time
            zone = datetime.now().astimezone().tzinfo
        local_now = ref.astimezone(zone)
        cand = local_now.replace(hour=hour, minute=int(mm or 0), second=0, microsecond=0)
        if cand <= local_now:
            cand += timedelta(days=1)
        return cand.astimezone(UTC)
    return None


class NoCapableProvider(ProjectOSError):
    """No authorized, usable provider has the capabilities a step requires."""


class ProviderRouter:
    def __init__(self, store: Store) -> None:
        self.store = store

    # ------------------------------------------------------------ limits
    def mark_limited(self, provider: str, message: str) -> datetime:
        until = parse_reset(message) or now() + DEFAULT_COOLDOWN
        self.store.kv_set(
            f"routing:limit:{provider}",
            json.dumps({"until": iso(until), "message": message[:300], "at": iso(now())}),
        )
        return until

    def limit(self, provider: str) -> dict[str, str] | None:
        raw = self.store.kv_get(f"routing:limit:{provider}")
        if not raw:
            return None
        data: dict[str, str] = json.loads(raw)
        if datetime.fromisoformat(data["until"]) <= now():
            return None
        return data

    def clear_limit(self, provider: str) -> None:
        self.store.kv_set(
            f"routing:limit:{provider}",
            json.dumps({"until": iso(now()), "message": "cleared", "at": iso(now())}),
        )

    def _why_not(self, p: str, required: set[str], access: str, exclude: set[str]) -> str:
        """Why one provider cannot take a step (capability vs. temporary unavailability)."""
        reasons = []
        lacking = capabilities.missing(self.store, p, access, required)
        if lacking:
            reasons.append(f"lacks {', '.join(sorted(lacking))}")
        if not installed(p):
            reasons.append("not installed")
        lim = self.limit(p)
        if lim:
            reasons.append(f"rate-limited until {lim.get('until', '?')[:16].replace('T', ' ')} UTC")
        if p in exclude:
            reasons.append("already failed in this step")
        return f"{p}: {', '.join(reasons) or 'unavailable'}"

    def next_reset(
        self,
        assignment: AgentAssignment,
        required: set[str] | None,
        access: str,
        exclude: set[str] | None = None,
        override: str | None = None,
    ) -> datetime | None:
        """When the step could run again if it only waits for rate limits: the earliest
        reset among installed, capable, not-yet-failed providers that are limited."""
        names = [override] if override else sorted({*assignment.pool(), *assignment.fallbacks()})
        resets = []
        for p in names:
            if p in (exclude or set()) or not installed(p):
                continue
            if not self.capable(p, required, access):
                continue
            lim = self.limit(p)
            if lim:
                resets.append(datetime.fromisoformat(lim["until"]))
        return min(resets) if resets else None

    def usable(self, provider: str) -> bool:
        return installed(provider) and self.limit(provider) is None

    # ------------------------------------------------------------ selection
    def capable(self, provider: str, required: set[str] | None, access: str) -> bool:
        return not required or not capabilities.missing(self.store, provider, access, required)

    def choose(
        self,
        role: str,
        assignment: AgentAssignment,
        *,
        affinity: str | None = None,
        exclude: set[str] | None = None,
        required: set[str] | None = None,
        access: str = "write",
        override: str | None = None,
    ) -> str:
        """Pick one provider. With `required` capabilities, only capable providers are
        eligible (weighted selection among them); NoCapableProvider if there is none.
        An explicit human `override` is used as is or refused — never silently replaced."""
        exclude = exclude or set()
        if override:
            if not installed(override):
                raise NoCapableProvider(f"{role}: override {override} is not installed")
            lacking = capabilities.missing(self.store, override, access, required or set())
            if lacking:
                raise NoCapableProvider(
                    f"{role}: override {override} lacks {', '.join(sorted(lacking))} "
                    f"(see `pos providers capabilities`)"
                )
            if override in exclude:
                raise NoCapableProvider(f"{role}: override {override} already failed here")
            return override

        def ok(p: str) -> bool:
            return p not in exclude and self.usable(p) and self.capable(p, required, access)

        if affinity and ok(affinity):
            return affinity
        pool = {p: w for p, w in assignment.pool().items() if ok(p)}
        if pool:
            return self._wrr(role, pool)
        for p in assignment.fallbacks():
            if ok(p):
                return p
        if required and (set(required) - capabilities.BASE_READ - capabilities.BASE_WRITE):
            names = sorted({*assignment.pool(), *assignment.fallbacks()})
            raise NoCapableProvider(
                f"{role}: no authorized provider is available with "
                f"{', '.join(sorted(required))} in {access} mode — "
                + "; ".join(self._why_not(p, required, access, exclude) for p in names)
            )
        # Nothing usable: return the primary so the caller gets a clear limit/unsupported error.
        return (
            assignment.provider
            if assignment.provider not in exclude
            else next(iter(assignment.pool()))
        )

    def _wrr(self, role: str, pool: dict[str, int]) -> str:
        """Smooth weighted round-robin (deterministic, persisted)."""
        key = f"routing:wrr:{role}"
        state: dict[str, int] = json.loads(self.store.kv_get(key) or "{}")
        total = sum(pool.values())
        best = None
        for p in sorted(pool):
            state[p] = state.get(p, 0) + pool[p]
            if best is None or state[p] > state[best]:
                best = p
        assert best is not None
        state[best] -= total
        self.store.kv_set(key, json.dumps({p: state[p] for p in pool}))
        return best
