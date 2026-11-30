"""
The gate's exit code: "skip" must not look like a crash.

WHY: the gate used to exit 0 for "poll" and 1 for "skip", and the workflow
read any non-zero exit as "skip" (`continue-on-error: true`, then
`steps.gate.outcome == 'success'`). Python also exits 1 on any uncaught
error -- a broken dependency at import, say -- so a crash read as "skip":
the run was green and the watcher was off. The same test sat inside the
poll loop, where a crash ended the loop early as if the slate were over.

Now: 0 = poll, SKIP_EXIT_CODE = skip, anything else = the gate crashed.
The gate step turns 0/skip into a `relevant` output and fails the run on
anything else; the loop keeps polling (fails open) after a gate crash but
still ends red.

No network: the workflow scripts run against a fake `python` and `sleep`.

    pip install pytest pyyaml && python -m pytest tests/test_gate_exit.py -q
"""

import os
import re
import subprocess
import sys
from unittest import mock

import pytest
import yaml

import wnba_playbyplay_cycle as cycle
import wnba_playbyplay_gate as gate

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORKFLOW = os.path.join(REPO, ".github", "workflows", "live-playbyplay.yml")

# What the tests below treat as "skip". Before the fix there is no constant
# and skip is 1 -- the same code as a crash, which is the fault.
SKIP_TODAY_OR_AFTER = getattr(cycle, "SKIP_EXIT_CODE", 1)
# For the workflow scripts, which are run against a fake gate.
SKIP_FOR_WORKFLOW = getattr(cycle, "SKIP_EXIT_CODE", 78)


# --------------------------------------------------------------------------
# Python level
# --------------------------------------------------------------------------

class TestSkipCode:
    def test_skip_code_is_distinct_from_success_and_from_python_errors(self):
        assert hasattr(cycle, "SKIP_EXIT_CODE"), "wnba_playbyplay_cycle.SKIP_EXIT_CODE is missing"
        # 1: any uncaught exception. 2: argparse / usage errors.
        assert cycle.SKIP_EXIT_CODE not in (0, 1, 2)
        assert isinstance(cycle.SKIP_EXIT_CODE, int) and 0 < cycle.SKIP_EXIT_CODE < 256

    def test_the_single_league_gate_uses_the_same_skip_code(self):
        assert getattr(gate, "SKIP_EXIT_CODE", None) == getattr(cycle, "SKIP_EXIT_CODE", "<missing>")

    def test_nothing_relevant_exits_with_the_skip_code(self, monkeypatch):
        monkeypatch.setattr(gate, "should_poll", lambda league=None: False)
        with pytest.raises(SystemExit) as stop:
            cycle.main(["gate"])
        assert stop.value.code == getattr(cycle, "SKIP_EXIT_CODE", "<no SKIP_EXIT_CODE>")

    def test_something_relevant_exits_0(self, monkeypatch):
        monkeypatch.setattr(gate, "should_poll", lambda league=None: True)
        with pytest.raises(SystemExit) as stop:
            cycle.main(["gate"])
        assert stop.value.code == 0

    def test_a_crash_while_deciding_still_fails_open(self, monkeypatch):
        monkeypatch.setattr(cycle, "any_league_relevant", mock.Mock(side_effect=RuntimeError("boom")))
        with pytest.raises(SystemExit) as stop:
            cycle.main(["gate"])
        assert stop.value.code == 0


def test_a_crash_at_import_is_neither_poll_nor_skip(tmp_path):
    """A broken dependency fails before main() runs, so main()'s own
    fail-open cannot catch it. Its exit code must not read as 'skip'."""
    stub = tmp_path / "stubs" / "curl_cffi"
    stub.mkdir(parents=True)
    (stub / "__init__.py").write_text('raise ImportError("simulated broken dependency release")\n')

    env = {k: v for k, v in os.environ.items()
           if not k.startswith("FIRSTIQ_") and k not in ("NBA_SPREADSHEET_ID", "PYTHONPATH")}
    env["PYTHONPATH"] = str(tmp_path / "stubs")
    # Belt and braces: should anything get as far as the network, fail fast.
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
        env[name] = "http://127.0.0.1:9"

    result = subprocess.run([sys.executable, "wnba_playbyplay_cycle.py", "gate"],
                            cwd=REPO, env=env, capture_output=True, text=True, timeout=60)
    assert "simulated broken dependency release" in result.stderr, result.stderr[-2000:]
    assert result.returncode != 0
    assert result.returncode != SKIP_TODAY_OR_AFTER, (
        f"a crash at import exits {result.returncode}, the same as 'skip'")


# --------------------------------------------------------------------------
# Workflow level
# --------------------------------------------------------------------------

@pytest.fixture(scope="module")
def steps():
    with open(WORKFLOW) as f:
        workflow = yaml.safe_load(f)
    return workflow["jobs"]["live-pbp"]["steps"]


def gate_step(steps):
    found = [s for s in steps if s.get("id") == "gate"]
    assert len(found) == 1, "no single step with id: gate"
    return found[0]


def loop_step(steps):
    found = [s for s in steps if "while" in s.get("run", "") and "poll" in s.get("run", "")]
    assert len(found) == 1, "no single poll-loop step"
    return found[0]


def credentials_step(steps):
    found = [s for s in steps if "credentials" in s.get("name", "").lower()]
    assert len(found) == 1, "no single credentials step"
    return found[0]


def handoff_step(steps):
    found = [s for s in steps if "wnba_playbyplay_selfchain.py" in s.get("run", "")]
    assert len(found) == 1, "no single hand-off step"
    return found[0]


def bash_argv(step, script_path):
    """How GitHub runs a `run:` script on ubuntu: `bash -e {0}` by default,
    `bash --noprofile --norc -eo pipefail {0}` with `shell: bash`."""
    if step.get("shell") == "bash":
        return ["bash", "--noprofile", "--norc", "-eo", "pipefail", str(script_path)]
    assert step.get("shell") in (None,), f"unexpected shell: {step.get('shell')}"
    return ["bash", "--noprofile", "--norc", "-e", str(script_path)]


def script_text(step):
    text = step["run"]
    assert "${{" not in text, "run: script contains a GitHub expression; the test must substitute it"
    return text


def write_exe(path, body):
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)


class TestWorkflowConditions:
    def test_the_gate_step_is_not_allowed_to_fail(self, steps):
        assert not gate_step(steps).get("continue-on-error", False)

    def test_nothing_branches_on_the_gate_steps_outcome(self, steps):
        for step in steps:
            assert "steps.gate.outcome" not in str(step.get("if", "")), step.get("name")

    @pytest.mark.parametrize("which", [credentials_step, loop_step, handoff_step],
                             ids=["credentials", "poll-loop", "hand-off"])
    def test_later_steps_branch_on_the_relevant_output(self, steps, which):
        assert "steps.gate.outputs.relevant" in str(which(steps).get("if", ""))

    @pytest.mark.parametrize("which", [gate_step, loop_step], ids=["gate", "poll-loop"])
    def test_the_workflow_uses_the_same_skip_code(self, steps, which):
        assert hasattr(cycle, "SKIP_EXIT_CODE"), "wnba_playbyplay_cycle.SKIP_EXIT_CODE is missing"
        assert re.search(rf"\b{cycle.SKIP_EXIT_CODE}\b", which(steps)["run"])


@pytest.fixture
def fake_bin(tmp_path):
    d = tmp_path / "bin"
    d.mkdir()
    return d


def base_env(fake_bin, tmp_path):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("FIRSTIQ_") and not k.startswith("GITHUB_")}
    env["PATH"] = f"{fake_bin}{os.pathsep}{env.get('PATH', '/usr/bin:/bin')}"
    env["GITHUB_OUTPUT"] = str(tmp_path / "github_output")
    (tmp_path / "github_output").write_text("")
    return env


class TestGateStepScript:
    def run_gate_step(self, steps, tmp_path, fake_bin, code):
        step = gate_step(steps)
        write_exe(fake_bin / "python", f'echo "fake python $*"\nexit {code}\n')
        script = tmp_path / "gate_step.sh"
        script.write_text(script_text(step))
        result = subprocess.run(bash_argv(step, script), cwd=tmp_path, env=base_env(fake_bin, tmp_path),
                                capture_output=True, text=True, timeout=20)
        output = (tmp_path / "github_output").read_text()
        return result, output

    def test_poll_sets_relevant_true(self, steps, tmp_path, fake_bin):
        result, output = self.run_gate_step(steps, tmp_path, fake_bin, 0)
        assert result.returncode == 0, result.stdout + result.stderr
        assert re.search(r"^relevant=true$", output, re.M), f"GITHUB_OUTPUT was {output!r}"

    def test_skip_sets_relevant_false_and_the_step_succeeds(self, steps, tmp_path, fake_bin):
        result, output = self.run_gate_step(steps, tmp_path, fake_bin, SKIP_FOR_WORKFLOW)
        assert result.returncode == 0, (
            f"gate exit {SKIP_FOR_WORKFLOW} (skip) failed the step: exit {result.returncode}")
        assert re.search(r"^relevant=false$", output, re.M), f"GITHUB_OUTPUT was {output!r}"

    @pytest.mark.parametrize("code", [1, 2])
    def test_a_crash_fails_the_step_with_an_error(self, steps, tmp_path, fake_bin, code):
        result, output = self.run_gate_step(steps, tmp_path, fake_bin, code)
        assert result.returncode != 0
        assert "::error::" in result.stdout, f"no ::error:: line in {result.stdout!r}"
        assert "relevant=true" not in output


class TestPollLoopScript:
    def run_loop(self, steps, tmp_path, fake_bin, gate_codes):
        step = loop_step(steps)
        log = tmp_path / "python.log"
        log.write_text("")
        seq = tmp_path / "gate_codes"
        seq.write_text("".join(f"{c}\n" for c in gate_codes))
        write_exe(fake_bin / "sleep", "exit 0\n")
        write_exe(fake_bin / "python", f"""\
echo "$*" >> "{log}"
case "$*" in
  *" poll") exit 0 ;;
  *" gate")
    code=$(head -n 1 "{seq}")
    if [ -z "$code" ]; then echo EXHAUSTED >> "{log}"; exit {SKIP_FOR_WORKFLOW}; fi
    tail -n +2 "{seq}" > "{seq}.next"; mv "{seq}.next" "{seq}"
    exit "$code" ;;
esac
echo "unexpected python call: $*" >&2
exit 99
""")
        script = tmp_path / "loop_step.sh"
        script.write_text(script_text(step))
        result = subprocess.run(bash_argv(step, script), cwd=tmp_path, env=base_env(fake_bin, tmp_path),
                                capture_output=True, text=True, timeout=20)
        calls = log.read_text().splitlines()
        assert "EXHAUSTED" not in calls, f"the loop asked the gate more often than expected: {calls}"
        polls = [c for c in calls if c.endswith(" poll")]
        return result, polls

    def test_skip_ends_the_loop(self, steps, tmp_path, fake_bin):
        result, polls = self.run_loop(steps, tmp_path, fake_bin, [SKIP_FOR_WORKFLOW])
        assert len(polls) == 1
        assert "Nothing relevant left" in result.stdout
        assert result.returncode == 0, result.stdout + result.stderr

    def test_poll_keeps_looping(self, steps, tmp_path, fake_bin):
        result, polls = self.run_loop(steps, tmp_path, fake_bin, [0, SKIP_FOR_WORKFLOW])
        assert len(polls) == 2
        assert result.stdout.count("Nothing relevant left") == 1
        assert result.returncode == 0, result.stdout + result.stderr

    def test_a_gate_crash_keeps_polling_and_ends_red(self, steps, tmp_path, fake_bin):
        result, polls = self.run_loop(steps, tmp_path, fake_bin, [1, SKIP_FOR_WORKFLOW])
        assert len(polls) == 2, (
            f"{len(polls)} poll(s): a gate crash ended the loop as if the slate were over")
        assert "::error::" in result.stdout
        assert result.stdout.count("Nothing relevant left") == 1
        assert result.returncode != 0
