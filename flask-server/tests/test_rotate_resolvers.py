import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "rotate_resolvers.py"


@pytest.fixture
def rot(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("rotate_resolvers", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for name in ("STATE", "LOCK", "OFF"):
        monkeypatch.setattr(module, name, str(tmp_path / name))
    module.restarts = []
    monkeypatch.setattr(module, "restart", module.restarts.append)
    monkeypatch.setattr(module, "exit_ip", lambda slot: {"a": "1.1.1.1", "b": "2.2.2.2"}[slot])
    return module


def answers(module, monkeypatch, **by_slot):
    queues = {slot: list(values) for slot, values in by_slot.items()}
    monkeypatch.setattr(module, "probe", lambda slot: queues[slot].pop(0))


def test_healthy_slots_are_left_alone(rot, monkeypatch):
    answers(rot, monkeypatch, a=[True], b=[True])
    rot.main()
    assert rot.restarts == []


def test_only_the_blocked_slot_is_restarted_until_it_works(rot, monkeypatch):
    answers(rot, monkeypatch, a=[False, False, True], b=[True])
    rot.main()
    assert rot.restarts == ["a", "a"]


def test_a_slot_that_never_recovers_is_backed_off(rot, monkeypatch):
    answers(rot, monkeypatch, a=[True], b=[False] * 4)
    rot.main()
    assert rot.restarts == ["b"] * 3
    answers(rot, monkeypatch, a=[True], b=[])
    rot.main()  # no probe of b while backed off
    assert rot.restarts == ["b"] * 3


def test_landing_on_the_other_slots_exit_does_not_count(rot, monkeypatch):
    monkeypatch.setattr(rot, "exit_ip", lambda slot: "1.1.1.1")
    answers(rot, monkeypatch, a=[False, True, True, True], b=[True])
    rot.main()
    assert rot.restarts == ["a"] * 3


def test_dry_run_and_off_switch_restart_nothing(rot, monkeypatch):
    answers(rot, monkeypatch, a=[False], b=[False])
    rot.main(dry=True)
    open(rot.OFF, "w").close()
    rot.main()
    assert rot.restarts == []
