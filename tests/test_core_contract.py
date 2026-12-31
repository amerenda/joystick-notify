"""The core lock, the core boundary and the contract file
(src/joystick_notify/core/CONTRACT.md)."""
import ast
import importlib.util
import inspect
import re
import sys
from pathlib import Path

from joystick_notify.core import sequencer

ROOT = Path(__file__).resolve().parent.parent
CORE = ROOT / "src" / "joystick_notify" / "core"
CONTRACT = (CORE / "CONTRACT.md").read_text()


def _core_lock():
    spec = importlib.util.spec_from_file_location("core_lock", ROOT / "tools" / "core_lock.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_core_is_equal_to_the_lock():
    assert _core_lock().problems() == []


def test_the_lock_check_finds_a_changed_file(monkeypatch):
    core_lock = _core_lock()
    hashes = core_lock.core_hashes()
    hashes["sequencer.py"] = "0" * 64
    hashes["new.py"] = "1" * 64
    del hashes["debounce.py"]
    monkeypatch.setattr(core_lock, "core_hashes", lambda: hashes)
    found = core_lock.problems()
    assert len(found) == 3
    assert any(line.startswith("sequencer.py changed") for line in found)
    assert any(line.startswith("new.py is not in core.lock") for line in found)
    assert any(line.startswith("debounce.py is in core.lock and not") for line in found)


def test_the_core_imports_only_the_standard_library_and_the_core():
    core_modules = {p.stem for p in CORE.glob("*.py")}
    bad = []
    for path in sorted(CORE.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.ImportFrom):
                if node.level == 0:
                    names = [node.module.split(".")[0]]
                elif node.level == 1 and (node.module or "").split(".")[0] in core_modules:
                    continue
                elif node.level == 1 and node.module is None and all(a.name in core_modules for a in node.names):
                    continue
                else:
                    bad.append(f"{path.name}: from {'.' * node.level}{node.module or ''}")
                    continue
            elif isinstance(node, ast.Import):
                names = [a.name.split(".")[0] for a in node.names]
            else:
                continue
            bad += [f"{path.name}: {n}" for n in names if n not in sys.stdlib_module_names]
    assert bad == []


def _order(label):
    line = re.search(rf"^- {label}: (.+)$", CONTRACT, re.M).group(1)
    return tuple(re.findall(r"`([a-z_]+)`", line))


def test_the_contract_gives_the_orders_of_the_sequencer():
    assert _order("Entry order") == sequencer.ENTER_ORDER
    assert _order("Stop order") == sequencer.STOP_ORDER
    assert _order("Exit order") == sequencer.EXIT_ORDER
    assert sequencer.SETUP_PHASES + (sequencer.APP_PHASE,) == sequencer.ENTER_ORDER
    assert sorted(sequencer.EXIT_ORDER) == sorted(sequencer.ENTER_ORDER)
    assert sequencer.IDLE_ENTER_ORDER == sequencer.ENTER_ORDER
    assert sequencer.IDLE_EXIT_ORDER == tuple(reversed(sequencer.ENTER_ORDER))


def _table_names(heading):
    section = CONTRACT.split(f"## {heading}")[1].split("\n## ")[0]
    return {m.group(1) for m in re.finditer(r"^\| `([a-z_]+)\(", section, re.M)}


def test_the_contract_lists_each_call_and_each_probe():
    calls = {n for n, f in inspect.getmembers(sequencer.Action, inspect.isfunction) if not n.startswith("_")}
    assert _table_names("Action interface") == calls
    assert _table_names("Probes") == set(sequencer.Probes.__dataclass_fields__)


def test_each_session_action_has_a_phase_of_the_contract(tmp_path):
    from joystick_notify.actions import session_actions
    from joystick_notify.config.schema import JoystickNotifyConfig
    from joystick_notify.core.health import Health
    from joystick_notify.manual_exit import ManualExitWatcher

    health = Health(path=tmp_path / "health.json")
    actions, probes = session_actions.build(JoystickNotifyConfig(), health, ManualExitWatcher(lambda: None, health))
    sequencer.Sequencer(actions, health, probes)  # raises on a wrong phase or name
    section = CONTRACT.split("## Phases")[1].split("\n## ")[0]
    for action in actions:
        row = re.search(rf"^\| `{action.phase}` \|.*$", section, re.M).group(0)
        assert f"`{action.name}`" in row
