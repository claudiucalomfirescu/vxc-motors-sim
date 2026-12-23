"""Daily budgets per user: how many calls, tokens and dollars each person's agents may use per UTC day.

PROXY_BUDGETS names a JSON file; without it nobody has a limit:

    {"*":    {"tokens": 50000},                 everyone who is not listed
     "omar": {"calls": 200, "usd": 0.25},       only these limits apply to omar
     "raj":  {}}                                no limit for raj

Usage is read from the log itself, so a budget survives restarts and always agrees with the dashboard.
The user is whoever X-Agent-User says: budgets stop runaway agents, they are not access control.
"""
import json
import sqlite3
import sys

UNITS = ("calls", "tokens", "usd")
USED_TODAY = """SELECT user, COUNT(*) AS calls, COALESCE(SUM(total_tokens), 0) AS tokens, COALESCE(SUM(cost_usd), 0) AS usd
                FROM calls WHERE ts >= ? AND COALESCE(route, '') != 'refused' GROUP BY user"""


class Budgets:
    def __init__(self, path, store):
        self.store = store
        self.limits = {}
        if path:
            with open(path, encoding="utf-8") as f:
                self.limits = json.load(f)
        for user, limit in self.limits.items():
            if unknown := set(limit) - set(UNITS):
                raise ValueError(f"{path}: {user}: unknown limit {sorted(unknown)}; use {', '.join(UNITS)}")

    def limit(self, user):
        return self.limits.get(user, self.limits.get("*", {}))

    def used_today(self, today):
        """{user: {"calls", "tokens", "usd"}} for one UTC day (YYYY-MM-DD)."""
        return {r["user"]: {u: r[u] for u in UNITS} for r in self.store.query(USED_TODAY, (today,))}

    def exceeded(self, user, today):
        """A sentence saying which limit is used up, or None if the user may go on."""
        limit = self.limit(user)
        if not limit:
            return None
        try:
            used = self.used_today(today).get(user, {})
        except sqlite3.Error as e:   # a broken log must not stop the agents
            print(f"budget not checked: {e}", file=sys.stderr, flush=True)
            return None
        for unit, most in limit.items():
            if used.get(unit, 0) >= most:
                return f"daily budget of {user} used up: {used.get(unit, 0):g} of {most:g} {unit}; it resets at 00:00 UTC"
        return None

    def status(self, today):
        used = self.used_today(today)
        names = sorted(set(used) | set(self.limits) - {"*"})
        return {u: {"used": used.get(u, dict.fromkeys(UNITS, 0)), "limit": self.limit(u)} for u in names}
