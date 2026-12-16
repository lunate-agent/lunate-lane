"""The opencode-go plan's meters, read before the lane starts a worker or reviewer session (lunate-lane#119).

Every session the lane starts runs on the same Go plan as the maintainer's own evals, and its monthly pool is
small. Before the feeder starts a worker and before the reviewer runs a review, `gate` reads the plan's meters
from OpenCode's usage endpoint (the one Hermes reads for `/usage`):

    GET <plan.usage_url>   Authorization: Bearer <the plan key>
    {"usage": {"rolling": {"percent", "resetsAt"}, "weekly": {...}, "monthly": {...}}}

Any meter at `plan.limit_percent` or over holds every new session; the monthly one holds at
`100 - plan.reserve_percent` when that is lower, which keeps a reserve for the maintainer. A reading that cannot
be had or does not name all three meters is a hold too (rule one: an unreadable meter is never room).

A hold is reported once, as `lane: plan meter <name> at N%` (or `lane: plan meter unknown — <reason>`), and again
only when its reason moves to another meter or to unknown. It is recorded in `<state>/plan-meter.json`, which the
feeder and the reviewer share and the digest reads; the first reading all under the limit removes it, says so,
and sessions start again.
"""

from __future__ import annotations

import json
import math
import os
import time
import urllib.error
import urllib.request

from scripts import common, harness
from scripts.common import LaneError, StateError

METERS = ("rolling", "weekly", "monthly")
RESUME = "lane: plan meters under the limit again — sessions resume"
UNKNOWN = "unknown"


class MeterError(LaneError):
    """The plan's meters could not be read, or the answer did not name every meter. Never carries the key."""


def read(cfg: common.Config) -> dict[str, float]:
    """{meter: percent used} for every meter in METERS, or MeterError naming what is missing."""
    try:
        token = harness.read_credential(cfg)
    except LaneError as exc:
        raise MeterError(f"the plan key could not be read ({exc})") from exc
    request = urllib.request.Request(cfg.plan_usage_url, method="GET", headers={
        "Authorization": f"Bearer {token}", "Accept": "application/json", "User-Agent": "lunate-lane"})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        raise MeterError(f"the usage endpoint answered {exc.code}") from None
    except Exception as exc:  # noqa: BLE001 — any failure to reach it is an unknown reading, named by its class
        raise MeterError(f"the usage endpoint could not be reached ({exc.__class__.__name__})") from None
    try:
        data = json.loads(raw)
    except ValueError:
        raise MeterError("the usage endpoint did not answer JSON") from None
    usage = data.get("usage") if isinstance(data, dict) else None
    if not isinstance(usage, dict):
        raise MeterError("the usage endpoint answered no usage")
    found = {}
    for name in METERS:
        window = usage.get(name)
        percent = window.get("percent") if isinstance(window, dict) else None
        try:
            value = float(percent) if not isinstance(percent, bool) and percent is not None else math.nan
        except (TypeError, ValueError):
            value = math.nan
        if not math.isfinite(value):
            raise MeterError(f"meter {name} was not reported")
        found[name] = value
    return found


def limit(cfg: common.Config, name: str) -> float:
    """The percent at which a meter holds sessions: the limit, and for the monthly one the reserve if stricter."""
    return min(cfg.plan_limit, 100 - cfg.plan_reserve) if name == "monthly" else cfg.plan_limit


def hold(cfg: common.Config) -> tuple[str, str] | None:
    """(the meter that holds, or UNKNOWN; the line that reports it), or None when sessions may start."""
    try:
        meters = read(cfg)
    except MeterError as exc:
        return UNKNOWN, f"lane: plan meter unknown — {exc}"
    for name in METERS:
        if meters[name] >= limit(cfg, name):
            return name, f"lane: plan meter {name} at {math.floor(meters[name])}%"
    return None


def _record_path():
    return common.state_dir() / "plan-meter.json"


def held() -> dict:
    """The standing hold ({"meter", "message", "at"}), or {} when there is none or it cannot be read."""
    try:
        data = json.loads(_record_path().read_text(encoding="utf-8"))
        return {"meter": str(data["meter"]), "message": str(data["message"]), "at": float(data["at"])}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def _write(meter: str, message: str) -> None:
    path = _record_path()
    tmp = path.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps({"meter": meter, "message": message, "at": time.time()}), encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        raise StateError(f"the plan-meter record {path} could not be written: {exc}") from exc


def gate(cfg: common.Config, job: str, dry_run: bool = False) -> bool:
    """True when a session may start now. A hold is logged once per reason (`held` keeps it between ticks and
    jobs); the first reading under every limit after one logs RESUME. A dry run reads, says, and records nothing."""
    found = hold(cfg)
    standing = held()
    if found is None:
        if standing and not dry_run:
            try:
                _record_path().unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                raise StateError(f"the plan-meter record could not be removed: {exc}") from exc
            common.log(job, RESUME)
        return True
    meter, message = found
    if dry_run:
        common.log(job, f"would start no session — {message}")
        return False
    _write(meter, message)  # the newest reading, for the digest
    if standing.get("meter") != meter:
        common.log(job, message)
    return False
