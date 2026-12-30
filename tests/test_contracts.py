import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from arc.contracts import (
    ContractError,
    trigger_holds,
    validate_contract_dict,
    load_contracts,
)
from arc.events import BatteryInfo, ProcessInfo, SystemSample

HERE = os.path.dirname(os.path.abspath(__file__))
SUITE = os.path.join(HERE, "..", "contracts", "examples", "full_suite.yaml")


def make_sample(procs=None, cpu=10.0, mem=40.0, load1=1.0, battery=BatteryInfo(80.0, True)):
    return SystemSample(ts=0.0, cpu_percent=cpu, mem_percent=mem, load1=load1,
                        battery=battery, procs=procs or [])


def proc(name, cmdline=None, pid=1, **kw):
    return ProcessInfo(pid=pid, name=name, cmdline=cmdline or name,
                       cpu_percent=kw.pop("cpu_percent", 0.1),
                       mem_percent=kw.pop("mem_percent", 0.1),
                       nice=kw.pop("nice", 0), status="running",
                       create_time=1.0, num_threads=1)


def minimal(**over):
    d = {
        "name": "t1",
        "trigger": {"type": "process_appears", "match": "gcc"},
        "actions": [{"type": "set_nice", "target": {"match": "gcc"}, "nice": 5}],
    }
    d.update(over)
    return d


class TestValidation:
    def test_example_suite_loads(self):
        contracts = load_contracts(SUITE)
        names = {c.name for c in contracts}
        assert {"compile-boost", "cpu-hot-guard", "battery-saver", "memory-guard"} <= names

    def test_minimal_valid(self):
        c = validate_contract_dict(minimal())
        assert c.name == "t1"
        assert c.restore_mode == "on_trigger_clear"

    def test_missing_name(self):
        with pytest.raises(ContractError):
            validate_contract_dict({"trigger": {"type": "process_appears", "match": "x"}, "actions": [{"type": "log"}]})

    def test_bad_trigger_type(self):
        with pytest.raises(ContractError):
            validate_contract_dict(minimal(trigger={"type": "telepathy"}))

    def test_bad_regex(self):
        with pytest.raises(ContractError):
            validate_contract_dict(minimal(trigger={"type": "process_appears", "match": "([unclosed"}))

    def test_timeout_needs_seconds(self):
        with pytest.raises(ContractError):
            validate_contract_dict(minimal(restore={"mode": "after_timeout"}))

    def test_action_needs_target(self):
        with pytest.raises(ContractError):
            validate_contract_dict(minimal(actions=[{"type": "set_nice", "nice": 5}]))


class TestTriggerEval:
    def test_process_appears(self):
        t = validate_contract_dict(minimal()).trigger
        assert trigger_holds(t, make_sample([proc("bash")])) is False
        assert trigger_holds(t, make_sample([proc("gcc", "gcc -c a.c")])) is True

    def test_metric_threshold(self):
        d = minimal(trigger={"type": "metric_threshold", "metric": "cpu_percent", "op": ">=", "threshold": 80})
        t = validate_contract_dict(d).trigger
        assert trigger_holds(t, make_sample(cpu=79.9)) is False
        assert trigger_holds(t, make_sample(cpu=85.0)) is True

    def test_battery_below_requires_unplugged(self):
        d = minimal(trigger={"type": "battery_below", "threshold": 25})
        t = validate_contract_dict(d).trigger
        assert trigger_holds(t, make_sample(battery=BatteryInfo(20.0, True))) is False
        assert trigger_holds(t, make_sample(battery=BatteryInfo(20.0, False))) is True
        assert trigger_holds(t, make_sample(battery=BatteryInfo(None, None))) is False

    def test_process_disappears(self):
        d = minimal(trigger={"type": "process_disappears", "match": "render"})
        t = validate_contract_dict(d).trigger
        assert trigger_holds(t, make_sample([proc("render")])) is False
        assert trigger_holds(t, make_sample([proc("bash")])) is True


class TestValidationHardening:
    """Malformed contracts must fail at load with ContractError, never at
    runtime on the coordinator thread (tests-first for Stage 1)."""

    def _bad(self, d):
        with pytest.raises(ContractError):
            validate_contract_dict(d)

    def test_bad_action_regex_rejected_at_load(self):
        self._bad(minimal(actions=[
            {"type": "set_nice", "target": {"match": "([unclosed"}, "nice": 5}]))

    def test_string_numbers_rejected(self):
        self._bad(minimal(actions=[
            {"type": "set_nice", "target": {"match": "gcc"}, "nice": "not-an-int"}]))
        self._bad(minimal(restore={"mode": "after_timeout", "timeout_sec": "1.5"}))
        self._bad(minimal(trigger={
            "type": "metric_threshold", "metric": "cpu_percent", "threshold": "80"}))

    def test_zero_timeout_is_valid(self):
        c = validate_contract_dict(minimal(
            restore={"mode": "after_timeout", "timeout_sec": 0}))
        assert c.restore_timeout_sec == 0.0

    def test_negative_and_nan_durations_rejected(self):
        self._bad(minimal(trigger={
            "type": "metric_threshold", "metric": "cpu_percent",
            "threshold": 80, "for_sec": -1}))
        self._bad(minimal(trigger={
            "type": "metric_threshold", "metric": "cpu_percent",
            "threshold": float("nan")}))
        self._bad(minimal(trigger={
            "type": "process_appears", "match": "gcc", "debounce_sec": -0.5}))
        self._bad(minimal(cooldown_sec=-1))

    def test_bool_is_not_a_number(self):
        self._bad(minimal(trigger={
            "type": "metric_threshold", "metric": "cpu_percent", "threshold": True}))

    def test_non_dict_contract_and_action_rejected(self):
        self._bad("not-a-dict")
        self._bad(minimal(actions=["set_nice"]))
        self._bad(minimal(restore="later"))

    def test_pid_must_be_positive_int(self):
        self._bad(minimal(actions=[
            {"type": "set_nice", "target": {"pid": -5}, "nice": 5}]))
        self._bad(minimal(actions=[
            {"type": "set_nice", "target": {"pid": "123"}, "nice": 5}]))

    def test_nice_range_enforced(self):
        self._bad(minimal(actions=[
            {"type": "set_nice", "target": {"match": "gcc"}, "nice": 99}]))

    def test_affinity_cpus_must_be_int_list(self):
        self._bad(minimal(actions=[
            {"type": "set_affinity", "target": {"match": "gcc"}, "cpus": "0,1"}]))
        self._bad(minimal(actions=[
            {"type": "set_affinity", "target": {"match": "gcc"}, "cpus": []}]))
        self._bad(minimal(actions=[
            {"type": "set_affinity", "target": {"match": "gcc"}, "cpus": [-1]}]))

    def test_battery_unknown_plugged_state_never_fires(self):
        t = validate_contract_dict(minimal(
            trigger={"type": "battery_below", "threshold": 25})).trigger
        assert trigger_holds(t, make_sample(battery=BatteryInfo(18.0, None))) is False

    def test_battery_op_must_be_below_sense(self):
        self._bad(minimal(trigger={
            "type": "battery_below", "threshold": 25, "op": ">="}))
        t = validate_contract_dict(minimal(trigger={
            "type": "battery_below", "threshold": 25, "op": "<="})).trigger
        assert trigger_holds(t, make_sample(battery=BatteryInfo(25.0, False))) is True

    def test_duplicate_names_rejected(self, tmp_path):
        p = tmp_path / "c.yaml"
        p.write_text(
            "contracts:\n"
            "  - name: dup\n"
            "    trigger: {type: process_appears, match: gcc}\n"
            "    actions: [{type: log}]\n"
            "  - name: dup\n"
            "    trigger: {type: process_appears, match: make}\n"
            "    actions: [{type: log}]\n")
        with pytest.raises(ContractError):
            load_contracts(str(p))

    def test_non_list_contracts_rejected(self, tmp_path):
        p = tmp_path / "c.yaml"
        p.write_text("contracts: 42\n")
        with pytest.raises(ContractError):
            load_contracts(str(p))

    def test_malformed_yaml_is_contract_error(self, tmp_path):
        p = tmp_path / "c.yaml"
        p.write_text("contracts: [unclosed\n")
        with pytest.raises(ContractError):
            load_contracts(str(p))
