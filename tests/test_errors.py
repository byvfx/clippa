"""Library code raises ClipperError; only cli.main turns it into an exit."""
import ast
import re
import sys

import pytest
from conftest import ROOT

from clippa import cli, setup
from clippa.errors import ClipperError, exit_code


def run_cli(monkeypatch, tmp_path, *argv):
    monkeypatch.setattr(sys, "argv", ["clipper", "--config", str(tmp_path / "clipper.toml"), *argv])
    with pytest.raises(SystemExit) as e:
        cli.main()
    return e.value.code


@pytest.mark.parametrize("raw, signed", [
    (1, 1),  # an ordinary failure: unchanged
    (-9, -9),  # already signed (POSIX): unchanged
    (3199971767, -1094995529),  # 0xBEBEBE37, Windows' unsigned form of ffmpeg's negative errno
    (4294967295, -1),  # 0xFFFFFFFF: ffmpeg's "no code" as the shell shows it
], ids=["small", "already-signed", "windows-ffmpeg", "all-bits"])
def test_exit_code_reads_what_windows_hands_back_as_signed(raw, signed):
    """A tool's negative errno comes back unsigned from Windows (0xBEBEBE37, 3199971767): a
    message must say -1094995529, the signed 32-bit value a person's shell prints, and leave a
    small or already-signed code alone."""
    assert exit_code(raw) == signed


def test_clipper_error_exits_1_with_its_message(tmp_path, monkeypatch, capsys):
    assert run_cli(monkeypatch, tmp_path, "--show", "nope", "shows") == 1
    assert "no [shows.nope]" in capsys.readouterr().err


def test_exit_status_passes_through(tmp_path, monkeypatch, capsys):
    """setup's EXIT_SYNC (3) tells deploy/bootstrap to install packages and rerun setup;
    doctor and setup return 0 on success."""
    def needs_sync(*a, **k):
        raise ClipperError(status=setup.EXIT_SYNC)
    monkeypatch.setattr(setup, "main", needs_sync)
    assert run_cli(monkeypatch, tmp_path, "setup") == 3
    assert capsys.readouterr().err == ""

    monkeypatch.setattr(setup, "main", lambda *a, **k: 0)
    assert run_cli(monkeypatch, tmp_path, "setup") == 0


def test_library_raises_no_system_exit():
    """`raise SystemExit` outside cli.py stops the bot or the war room instead of failing one
    action. cli.py is the boundary: it exits with a status."""
    found = []
    for path in sorted((ROOT / "clippa").rglob("*.py")):
        if path.name == "cli.py":
            continue
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if re.search(r"raise SystemExit\b|sys\.exit\(", line):
                found.append(f"{path.name}:{n}")
    assert not found, "raise ClipperError instead: " + ", ".join(found)


def test_no_status_wrapped_as_a_message():
    """ClipperError's first argument is a message; an exit status goes in status=."""
    found = []
    for path in sorted((ROOT / "clippa").rglob("*.py")):
        if path.name == "errors.py":
            continue
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            m = re.search(r"ClipperError\(([^)]*)", line)
            if m and m.group(1) and not re.match(r"""\s*(f?["']|\(|str\(|status=|$)""", m.group(1)):
                found.append(f"{path.name}:{n}")
    assert not found, ", ".join(found)


def raw_tool_failures(source: str) -> list[tuple[str, int]]:
    """(function, line) of every subprocess call that raises CalledProcessError (check=..., or
    check_call / check_output) with no handler for it in the same function."""
    found: list[tuple[str, int]] = []

    def visit(node: ast.AST, fn: str, caught: bool) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            fn, caught = node.name, False
        if isinstance(node, ast.Try):
            handles = any("CalledProcessError" in ast.unparse(h.type) for h in node.handlers if h.type)
            for child in node.body:
                visit(child, fn, caught or handles)
            for child in [*node.handlers, *node.orelse, *node.finalbody]:
                visit(child, fn, caught)
            return
        if isinstance(node, ast.Call) and not caught:
            name = ast.unparse(node.func)
            checked = any(k.arg == "check" and ast.unparse(k.value) != "False" for k in node.keywords)
            if name in ("subprocess.check_call", "subprocess.check_output") or (name == "subprocess.run" and checked):
                found.append((fn, node.lineno))
        for child in ast.iter_child_nodes(node):
            visit(child, fn, caught)

    visit(ast.parse(source), "<module>", False)
    return found


def test_a_tools_failure_is_one_line():
    """ffmpeg's raw CalledProcessError is a traceback with the whole command in it, the share's
    paths too, in run.json, the DM and the war room. It was made one line a module at a time (#422,
    #449, #453, the 2026-12-13 audit's 107 and 121)."""
    found = []
    for path in sorted((ROOT / "clippa").rglob("*.py")):
        if path.name.startswith("modal_"):  # these run on Modal without the package
            continue
        found += [f"clippa/{path.relative_to(ROOT / 'clippa').as_posix()}:{n} ({fn})"
                  for fn, n in raw_tool_failures(path.read_text(encoding="utf-8"))]
    assert not found, ("run the tool with media.run([...], \"read x.ts\") (clippa/media.py), which raises a one-line "
                       "ClipperError, or catch CalledProcessError in the function: " + ", ".join(found))


@pytest.mark.parametrize("code, flagged", [
    ("subprocess.run(cmd, check=True)", True),
    ("subprocess.run(cmd, check=not at)", True),
    ("subprocess.check_output(cmd)", True),
    ("subprocess.run(cmd, check=False)", False),
    ("subprocess.run(cmd)", False),
    ("media.run(cmd, 'read x.ts')", False),
    ("try:\n        subprocess.run(cmd, check=True)\n    except subprocess.CalledProcessError:\n        pass", False),
    ("try:\n        subprocess.run(cmd, check=True)\n    except OSError:\n        pass", True),
])
def test_the_scan_tells_a_raw_tool_failure(code, flagged):
    assert bool(raw_tool_failures(f"def f():\n    {code}\n")) is flagged
