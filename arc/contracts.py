"""Contract model and per-contract lifecycle state machine.

A resource contract has three primary components (per the ARC design):
  * a trigger condition   - when the policy should activate,
  * one or more actions   - what resource changes to enforce,
  * a restoration rule    - when and how to revert those changes.

Lifecycle:  IDLE -> PENDING -> ACTIVE -> RESTORING -> IDLE (cooldown)
"""

from __future__ import annotations

import dataclasses
import math
import re
import time
from enum import Enum
from typing import Optional

from .events import SystemSample

VALID_TRIGGER_TYPES = {"process_appears", "process_disappears", "metric_threshold", "battery_below"}
VALID_METRICS = {"cpu_percent", "mem_percent", "load1"}
VALID_ACTION_TYPES = {"set_nice", "set_affinity", "suspend", "resume", "cgroup_limit", "log"}
VALID_RESTORE_MODES = {"on_trigger_clear", "after_timeout", "never"}
OPS = {">": lambda a, b: a > b, ">=": lambda a, b: a >= b, "<": lambda a, b: a < b, "<=": lambda a, b: a <= b, "==": lambda a, b: a == b}


class ContractError(ValueError):
    pass


class State(str, Enum):
    IDLE = "IDLE"
    PENDING = "PENDING"   # trigger seen, waiting out debounce / hold time
    ACTIVE = "ACTIVE"     # actions applied
    RESTORING = "RESTORING"


@dataclasses.dataclass
class Trigger:
    type: str
    match: Optional[str] = None
    metric: Optional[str] = None
    op: str = ">="
    threshold: Optional[float] = None
    for_sec: float = 0.0          # how long the condition must hold
    debounce_sec: float = 0.5     # anti-flap for process events
    _rx: Optional[re.Pattern] = dataclasses.field(default=None, repr=False)

    def compile(self):
        if self.match:
            self._rx = re.compile(self.match, re.IGNORECASE)
        return self


@dataclasses.dataclass
class Contract:
    name: str
    description: str
    trigger: Trigger
    actions: list
    restore_mode: str = "on_trigger_clear"
    restore_timeout_sec: Optional[float] = None
    cooldown_sec: float = 3.0
    enabled: bool = True


@dataclasses.dataclass
class ContractRuntime:
    """Mutable state owned by the engine for one contract."""

    contract: Contract
    state: State = State.IDLE
    met_since: Optional[float] = None
    clear_since: Optional[float] = None
    activated_at: Optional[float] = None
    applied_changes: list = dataclasses.field(default_factory=list)
    activations: int = 0
    restorations: int = 0
    last_error: str = ""
    cooldown_until: float = 0.0


# ---------------------------------------------------------------------------
# Trigger evaluation
# ---------------------------------------------------------------------------

def trigger_holds(trigger: Trigger, sample: SystemSample) -> bool:
    """Pure predicate: is the contract's trigger condition true right now?"""
    t = trigger
    if t.type == "process_appears":
        return len(sample.find_procs(t._rx)) > 0
    if t.type == "process_disappears":
        return len(sample.find_procs(t._rx)) == 0
    if t.type == "metric_threshold":
        value = {"cpu_percent": sample.cpu_percent, "mem_percent": sample.mem_percent, "load1": sample.load1}[t.metric]
        if value is None:
            return False
        return OPS[t.op](value, t.threshold)
    if t.type == "battery_below":
        b = sample.battery
        # Three-valued sensor logic: unknown percent or unknown plug state
        # must never fire (a sensor-less desktop reports plugged=None).
        if b.percent is None or b.plugged is None or t.threshold is None:
            return False
        if b.plugged is not False:
            return False
        # Legacy hand-built triggers may carry the dataclass default ">=";
        # battery_below is by definition a below-threshold condition.
        op = t.op if t.op in ("<", "<=") else "<"
        return OPS[op](b.percent, t.threshold)
    return False


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def _finite_number(value, where: str, field: str, *, minimum=None, maximum=None) -> float:
    """Validate a real numeric field. Strings/bools/NaN are schema errors,
    not values to discover at enforcement time."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ContractError(f"{where}: {field} must be a number, got {value!r}")
    result = float(value)
    if not math.isfinite(result):
        raise ContractError(f"{where}: {field} must be finite, got {value!r}")
    if minimum is not None and result < minimum:
        raise ContractError(f"{where}: {field} must be >= {minimum}, got {value!r}")
    if maximum is not None and result > maximum:
        raise ContractError(f"{where}: {field} must be <= {maximum}, got {value!r}")
    return result


def _int_value(value, where: str, field: str, *, minimum=None, maximum=None) -> int:
    """Validate an integer field (integral floats accepted, strings not)."""
    if isinstance(value, bool) or not isinstance(value, int):
        if not (isinstance(value, float) and math.isfinite(value) and value.is_integer()):
            raise ContractError(f"{where}: {field} must be an integer, got {value!r}")
    result = int(value)
    if minimum is not None and result < minimum:
        raise ContractError(f"{where}: {field} must be >= {minimum}, got {value!r}")
    if maximum is not None and result > maximum:
        raise ContractError(f"{where}: {field} must be <= {maximum}, got {value!r}")
    return result


def _validate_target(action: dict, where: str, atype: str) -> None:
    target = action.get("target")
    if atype == "log":
        if target is not None and not isinstance(target, dict):
            raise ContractError(f"{where}: action log target must be a mapping")
        return
    if not isinstance(target, dict) or ("match" not in target and "pid" not in target):
        raise ContractError(f"{where}: action {atype} needs target.match or target.pid")
    if "match" in target:
        match = target["match"]
        if not isinstance(match, str) or not match:
            raise ContractError(f"{where}: action {atype} target.match must be a non-empty string")
        try:
            re.compile(match, re.IGNORECASE)
        except re.error as e:
            raise ContractError(
                f"{where}: bad target.match regex for action {atype}: {e}") from e
    if "pid" in target:
        _int_value(target["pid"], where, f"action {atype} target.pid", minimum=1)
    if "limit" in target:
        _int_value(target["limit"], where, f"action {atype} target.limit", minimum=1)


def _validate_action_fields(action: dict, where: str, atype: str) -> None:
    if atype == "set_nice":
        if "nice" not in action:
            raise ContractError(f"{where}: action set_nice requires 'nice'")
        _int_value(action["nice"], where, "action set_nice nice", minimum=-20, maximum=19)
    elif atype == "set_affinity":
        cpus = action.get("cpus")
        if not isinstance(cpus, list) or not cpus:
            raise ContractError(f"{where}: action set_affinity requires a non-empty 'cpus' list")
        for cpu in cpus:
            _int_value(cpu, where, "action set_affinity cpus entry", minimum=0)
    elif atype == "cgroup_limit":
        group = action.get("group", "arc_managed")
        if (not isinstance(group, str) or not group or group in (".", "..")
                or "/" in group or "\\" in group):
            raise ContractError(f"{where}: action cgroup_limit has an invalid 'group' name")
        if "cpu_quota" in action:
            _int_value(action["cpu_quota"], where, "action cgroup_limit cpu_quota", minimum=1)
        if "mem_max" in action:
            _int_value(action["mem_max"], where, "action cgroup_limit mem_max", minimum=1)
    elif atype == "log":
        if "message" in action and not isinstance(action["message"], str):
            raise ContractError(f"{where}: action log 'message' must be a string")
    if "optional" in action and not isinstance(action["optional"], bool):
        raise ContractError(f"{where}: action {atype} 'optional' must be true/false")


def validate_contract_dict(d: dict, index: int = 0) -> Contract:
    if not isinstance(d, dict):
        raise ContractError(
            f"contract #{index + 1}: must be a mapping, got {type(d).__name__}")
    name = d.get("name")
    where = f"contract #{index + 1}" + (f" ({name})" if isinstance(name, str) and name else "")
    if not isinstance(name, str) or not name.strip():
        raise ContractError(f"{where}: missing 'name'")

    trig = d.get("trigger")
    if not isinstance(trig, dict):
        raise ContractError(f"{where}: missing 'trigger' block")
    ttype = trig.get("type")
    if ttype not in VALID_TRIGGER_TYPES:
        raise ContractError(f"{where}: trigger.type must be one of {sorted(VALID_TRIGGER_TYPES)}")

    match = trig.get("match")
    if ttype in ("process_appears", "process_disappears"):
        if not isinstance(match, str) or not match:
            raise ContractError(f"{where}: trigger.match regex required for {ttype}")
    elif match is not None and (not isinstance(match, str) or not match):
        raise ContractError(f"{where}: trigger.match must be a non-empty string")

    op = trig.get("op", "<" if ttype == "battery_below" else ">=")
    if op not in OPS:
        raise ContractError(f"{where}: unknown trigger.op {op!r}")
    if ttype == "battery_below" and op not in ("<", "<="):
        raise ContractError(f"{where}: battery_below trigger.op must be '<' or '<='")

    threshold = None
    if ttype == "metric_threshold":
        if trig.get("metric") not in VALID_METRICS:
            raise ContractError(f"{where}: trigger.metric must be one of {sorted(VALID_METRICS)}")
        if trig.get("threshold") is None:
            raise ContractError(f"{where}: trigger.threshold required")
        threshold = _finite_number(trig["threshold"], where, "trigger.threshold")
    elif ttype == "battery_below":
        if trig.get("threshold") is None:
            raise ContractError(f"{where}: trigger.threshold required for battery_below")
        threshold = _finite_number(
            trig["threshold"], where, "trigger.threshold", minimum=0, maximum=100)

    for_sec = _finite_number(trig.get("for_sec", 0.0), where, "trigger.for_sec", minimum=0)
    debounce_sec = _finite_number(
        trig.get("debounce_sec", 0.5), where, "trigger.debounce_sec", minimum=0)

    actions = d.get("actions")
    if not isinstance(actions, list) or not actions:
        raise ContractError(f"{where}: 'actions' must be a non-empty list")
    for pos, a in enumerate(actions):
        if not isinstance(a, dict):
            raise ContractError(
                f"{where}: actions[{pos}] must be a mapping, got {type(a).__name__}")
        if a.get("type") not in VALID_ACTION_TYPES:
            raise ContractError(f"{where}: unknown action.type {a.get('type')!r}")
        _validate_target(a, where, a["type"])
        _validate_action_fields(a, where, a["type"])

    restore = d.get("restore") or {}
    if not isinstance(restore, dict):
        raise ContractError(f"{where}: 'restore' must be a mapping")
    mode = restore.get("mode", "on_trigger_clear")
    if mode not in VALID_RESTORE_MODES:
        raise ContractError(f"{where}: restore.mode must be one of {sorted(VALID_RESTORE_MODES)}")
    timeout_sec = None
    if restore.get("timeout_sec") is not None:
        timeout_sec = _finite_number(
            restore["timeout_sec"], where, "restore.timeout_sec", minimum=0)
    if mode == "after_timeout" and timeout_sec is None:
        raise ContractError(f"{where}: restore.timeout_sec required for after_timeout")

    try:
        trigger = Trigger(
            type=ttype,
            match=match,
            metric=trig.get("metric"),
            op=op,
            threshold=threshold,
            for_sec=for_sec,
            debounce_sec=debounce_sec,
        ).compile()
    except re.error as e:
        raise ContractError(f"{where}: bad trigger.match regex: {e}") from e

    description = d.get("description", "")
    if not isinstance(description, str):
        raise ContractError(f"{where}: 'description' must be a string")
    enabled = d.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ContractError(f"{where}: 'enabled' must be true/false")

    return Contract(
        name=name,
        description=description,
        trigger=trigger,
        actions=actions,
        restore_mode=mode,
        restore_timeout_sec=timeout_sec,
        cooldown_sec=_finite_number(d.get("cooldown_sec", 3.0), where, "cooldown_sec", minimum=0),
        enabled=enabled,
    )


def load_contracts(path: str) -> list:
    import yaml

    with open(path, encoding="utf-8") as f:
        try:
            data = yaml.safe_load(f)
        except yaml.YAMLError as e:
            raise ContractError(f"invalid YAML: {e}") from e
    if not isinstance(data, dict) or "contracts" not in data:
        raise ContractError("file must contain a top-level 'contracts' list")
    raw = data["contracts"]
    if not isinstance(raw, list) or not raw:
        raise ContractError("'contracts' must be a non-empty list")
    contracts = [validate_contract_dict(c, i) for i, c in enumerate(raw)]
    seen: set = set()
    for c in contracts:
        if c.name in seen:
            raise ContractError(f"duplicate contract name {c.name!r}")
        seen.add(c.name)
    return contracts
