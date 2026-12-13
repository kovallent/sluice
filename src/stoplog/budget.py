"""Running spend budgets per session and per agent.

Spend is *reserved* at the estimate before a query runs, so parallel queries cannot
overrun a budget together, then settled at the actual cost when the warehouse reports
one (BigQuery bytes billed) or kept at the estimate otherwise.
"""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .ast_guard import Finding
from .policy import BudgetRules


@dataclass
class Reservation:
    agent_id: str
    session_id: str
    usd: float
    ts: float
    settled: bool = False


class BudgetTracker:
    def __init__(self, rules: BudgetRules, *, clock=time.time):
        self.rules = rules
        self._clock = clock
        self._lock = threading.Lock()
        self._session: dict[str, float] = {}
        # agent_id -> list of (ts, usd) inside the rolling window
        self._agent: dict[str, list[list[float]]] = {}
        self._path = Path(rules.state_file) if rules.state_file else None
        self._load()

    # -- persistence ---------------------------------------------------------
    def _load(self) -> None:
        if not self._path or not self._path.exists():
            return
        try:
            data = json.loads(self._path.read_text())
            self._agent = {k: [list(e) for e in v] for k, v in data.get("agents", {}).items()}
        except (OSError, ValueError) as e:
            # A corrupt budget file must not reset budgets to zero silently.
            raise RuntimeError(f"budget state file {self._path} is unreadable: {e}") from e

    def _save(self) -> None:
        if not self._path:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"agents": self._agent}))
        os.replace(tmp, self._path)

    # -- accounting ----------------------------------------------------------
    def _agent_spend(self, agent_id: str) -> float:
        cutoff = self._clock() - self.rules.agent_window_hours * 3600
        entries = [e for e in self._agent.get(agent_id, []) if e[0] >= cutoff]
        self._agent[agent_id] = entries
        return sum(e[1] for e in entries)

    def snapshot(self, agent_id: str, session_id: str) -> dict:
        with self._lock:
            return {
                "session_spent_usd": round(self._session.get(session_id, 0.0), 6),
                "session_limit_usd": self.rules.per_session_usd,
                "agent_spent_usd": round(self._agent_spend(agent_id), 6),
                "agent_limit_usd": self.rules.per_agent_usd,
                "agent_window_hours": self.rules.agent_window_hours,
            }

    def check(self, agent_id: str, session_id: str, usd: float) -> Finding | None:
        """Would spending `usd` exceed a budget? Does not reserve."""
        with self._lock:
            return self._over(agent_id, session_id, usd)

    def _over(self, agent_id: str, session_id: str, usd: float) -> Finding | None:
        s = self._session.get(session_id, 0.0)
        a = self._agent_spend(agent_id)
        r = self.rules
        if r.per_session_usd is not None and s + usd > r.per_session_usd:
            return Finding(
                "session_budget",
                f"Session budget exceeded: spent ${s:,.2f} + estimated ${usd:,.2f} > ${r.per_session_usd:,.2f}.",
            )
        if r.per_agent_usd is not None and a + usd > r.per_agent_usd:
            return Finding(
                "agent_budget",
                f"Agent budget exceeded: ${a:,.2f} spent in the last {r.agent_window_hours:g}h + "
                f"estimated ${usd:,.2f} > ${r.per_agent_usd:,.2f}.",
            )
        return None

    def reserve(self, agent_id: str, session_id: str, usd: float) -> tuple[Reservation | None, Finding | None]:
        """Reserve `usd`, or return a blocking Finding if a budget would be exceeded."""
        with self._lock:
            over = self._over(agent_id, session_id, usd)
            if over:
                return None, over
            now = self._clock()
            self._session[session_id] = self._session.get(session_id, 0.0) + usd
            self._agent.setdefault(agent_id, []).append([now, usd])
            self._save()
            return Reservation(agent_id, session_id, usd, now), None

    def settle(self, res: Reservation, actual_usd: float | None) -> None:
        """Replace the reserved amount with the actual one (None keeps the estimate)."""
        if res.settled or actual_usd is None:
            res.settled = True
            return
        with self._lock:
            delta = actual_usd - res.usd
            self._session[res.session_id] = max(0.0, self._session.get(res.session_id, 0.0) + delta)
            for e in self._agent.get(res.agent_id, []):
                if e[0] == res.ts and abs(e[1] - res.usd) < 1e-12:
                    e[1] = actual_usd
                    break
            res.settled = True
            self._save()
