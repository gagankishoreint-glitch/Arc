"""Verification primitives: compare observed OS state with ARC's records.

Two uses:
* after a mutation, read back and confirm the intended state took effect;
* before a restoration, confirm the process is still in a state ARC
  recognises (the state ARC applied, or the state ARC found originally).
  A *third* state means someone else changed the process meanwhile — the
  restoration must not blindly overwrite it (recorded as a conflict and
  left pending for an operator).
"""

from __future__ import annotations


def _values_equal(key: str, a, b) -> bool:
    if key == "cpus" and isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        return sorted(a) == sorted(b)
    return a == b


def state_matches(observed: dict, expected: dict) -> bool:
    """True if every expected key is present in observed with equal value."""
    return all(k in observed and _values_equal(k, observed[k], v)
               for k, v in expected.items())


# State keys that define each action's effect / original condition.
_RELEVANT_KEYS = {
    "set_nice": ("nice",),
    "set_affinity": ("cpus",),
    "cgroup_limit": ("cgroup_path",),
}


def restore_is_safe(action_type: str, previous: dict, new: dict, observed: dict) -> bool:
    """May restoration proceed without overwriting an external change?

    Safe iff the observed state matches what ARC applied (``new``) or what
    ARC originally found (``previous``) — i.e. the current state is one ARC
    can account for. Anything else is a third state owned by someone else.
    """
    if not observed:
        return False
    if action_type == "suspend":
        # ARC's effect is "stopped"; the original may have been any status.
        status = observed.get("status")
        if status is None:
            return False
        return status == "stopped" or status == previous.get("status")
    if action_type == "resume":
        # resume has no inverse record; there is nothing to overwrite.
        return True
    keys = _RELEVANT_KEYS.get(action_type, ())
    if not keys:
        return True  # unknown action: caller/policy decides, nothing to verify
    expected_new = {k: new[k] for k in keys if k in new}
    expected_prev = {k: previous[k] for k in keys if k in previous}
    if expected_new and state_matches(observed, expected_new):
        return True
    if expected_prev and state_matches(observed, expected_prev):
        return True
    if not expected_new and not expected_prev:
        return True
    return False
