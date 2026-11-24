"""Auto Fix: one all-or-nothing repair of every codegen FAIL, CLI and engine."""

import hashlib
import json
import shutil
import zipfile
from pathlib import Path

import pytest

from compare_tool import consistency
from compare_tool.consistency import current_tree_check
from compare_tool.arxml_handler.arxml_parser import NS
from compare_tool.fix_suggestions import (AutoFixError, apply_auto_fix, auto_fix_suggestion,
                                          changed_files, plan_auto_fix, undo_auto_fix)
from compare_tool.main import main
from conftest import element


def digest(folder):
    h = hashlib.sha256()
    for path in sorted(Path(folder).rglob("*")):
        if path.is_file():
            h.update(path.relative_to(folder).as_posix().encode())
            h.update(path.read_bytes())
    return h.hexdigest()


def mtimes(folder):
    return {p.relative_to(folder).as_posix(): p.stat().st_mtime_ns
            for p in Path(folder).rglob("*") if p.is_file()}


def code_file(layout):
    return layout["current"] / "src" / "codegen" / "Ctrl_autosar_rtw" / "Ctrl.c"


def add_to_run(layout, statement):
    """Add one statement to the generated runnable body in CURRENT only."""
    path = code_file(layout)
    text = path.read_text(encoding="utf-8")
    old = "void Run(void) { Rte_Read_RPort_New(); }"
    assert old in text
    path.write_text(text.replace(old, "void Run(void) { Rte_Read_RPort_New(); " + statement + " }"),
                    encoding="utf-8")


def policy_file(tmp_path, **changes):
    config = consistency.load_checker_config(None)
    config.update(changes)
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    return path, config


# --- (a) only fixable codegen FAILs ------------------------------------------------

def test_available_apply_recheck_and_undo(codegen_layout):
    layout = codegen_layout()
    current = layout["current"]
    check = current_tree_check(current)
    assert [f["category"] for f in check.findings if f["severity"] == "fail"] == ["codegen"]
    before, before_times = digest(current), mtimes(current)
    fix = plan_auto_fix(current, check)
    assert fix.available and fix.count == 1, fix.blockers
    assert str(fix.summary()) == "Auto Fix: available (1)"
    assert fix.fixes
    assert digest(current) == before          # planning never writes
    result = apply_auto_fix(fix)
    assert not fix.available                  # a plan is used once
    assert changed_files(result, current) == ["arxml/Ctrl_component.arxml",
                                              "arxml/Dict_interface.arxml"]
    assert current_tree_check(current).status == "PASS"
    undo_auto_fix(result)
    assert digest(current) == before
    assert mtimes(current) == before_times
    assert current_tree_check(current).exit_code == 1


def test_no_codegen_failure_means_nothing_to_fix(codegen_layout):
    layout = codegen_layout()
    check = current_tree_check(layout["current"])
    check.findings[:] = [f for f in check.findings if f["category"] != "codegen"]
    fix = plan_auto_fix(layout["current"], check)
    assert not fix.available and not fix.blockers and fix.count == 0
    assert str(fix.summary()) == "Auto Fix: no codegen errors to fix"


# --- (b) one non-fixable codegen FAIL blocks everything ----------------------------

def test_one_codegen_failure_it_cannot_fix_blocks_all(codegen_layout):
    layout = codegen_layout()
    current = layout["current"]
    check = current_tree_check(current)
    # beside the fixable finding, an access-mode mismatch: a codegen error
    # only regeneration resolves
    check.findings.append({"reason": "ACCESS_MODE_MISMATCH", "severity": "fail",
                           "category": "codegen", "file": "src/x.c"})
    before = digest(current)
    fix = plan_auto_fix(current, check)
    assert not fix.available
    assert str(fix.summary()) == "Auto Fix: blocked"
    assert any("cannot be fixed automatically; regenerate the code" in str(b) for b in fix.blockers)
    with pytest.raises(AutoFixError):
        apply_auto_fix(fix)
    assert digest(current) == before


# --- (c) a rule violation never blocks and is never touched ------------------------

def test_rule_violation_stays_while_codegen_errors_are_fixed(codegen_layout, tmp_path, capsys):
    layout = codegen_layout()
    add_to_run(layout, "banned();")
    path, config = policy_file(tmp_path, forbidden_functions=["banned"])
    current = layout["current"]
    check = current_tree_check(current, config)
    assert {f["category"] for f in check.findings if f["severity"] == "fail"} == {"codegen", "rule"}
    fix = plan_auto_fix(current, check, config)
    assert fix.available and fix.count == 1, fix.blockers
    fix.close()
    out_json = tmp_path / "out.json"
    code = main(["--check-current", str(current), "--consistency-config", str(path),
                 "--auto-fix", "--json", str(out_json)])
    out = capsys.readouterr().out
    assert code == 1                                  # the rule violation remains
    assert "Auto Fix applied: 1 codegen error(s) fixed" in out
    after = current_tree_check(current, config)
    assert [f["reason"] for f in after.findings if f["severity"] == "fail"] == ["FORBIDDEN_FUNCTION"]
    doc = json.loads(out_json.read_text(encoding="utf-8"))
    assert doc["exit_code"] == 1
    assert [f["rule"] for f in doc["current_check"]["findings"]] == ["FORBIDDEN_FUNCTION"]
    assert doc["auto_fix"]["applied"] is True and doc["auto_fix"]["count"] == 1


# --- (d) a blocked plan (preflight conflict) writes nothing ------------------------

def test_plan_conflict_blocks_and_writes_nothing(codegen_layout):
    layout = codegen_layout()
    # Master already defines /Pkg/If/New, differently from the generated one:
    # a real Master/Source conflict, which the preflight refuses
    master = layout["master"] / "Dict_interface.arxml"
    text = master.read_text(encoding="utf-8")
    master.write_text(text.replace(
        "<DATA-ELEMENTS></DATA-ELEMENTS>",
        "<DATA-ELEMENTS>" + element(extra="<CATEGORY>OTHER</CATEGORY>") + "</DATA-ELEMENTS>"),
        encoding="utf-8")
    current = layout["current"]
    check = current_tree_check(current)
    before = digest(current)
    fix = plan_auto_fix(current, check)
    assert not fix.available
    assert any("ARXML preflight blocked" in str(b) and "/Pkg/If/New" in str(b)
               and "differs" in str(b) for b in fix.blockers), fix.blockers
    assert digest(current) == before


def test_xsd_failure_blocks(codegen_layout, tmp_path):
    layout = codegen_layout()
    # an R4 schema whose AUTOSAR root allows no content: the patched output
    # is really validated, and rejected
    xsd = tmp_path / "AUTOSAR_00047.xsd"
    xsd.write_text('<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema" '
                   'targetNamespace="{0}" xmlns="{0}" elementFormDefault="qualified">'
                   '<xs:element name="AUTOSAR"><xs:complexType/></xs:element></xs:schema>'.format(NS),
                   encoding="utf-8")
    check = current_tree_check(layout["current"])
    fix = plan_auto_fix(layout["current"], check, xsd=str(xsd))
    assert not fix.available
    assert any("XSD validation failed" in str(b) for b in fix.blockers), fix.blockers


def test_rows_never_read_fixable_while_the_fix_is_blocked(codegen_layout, capsys):
    layout = codegen_layout()
    add_to_run(layout, "Rte_Read_RPort_Other();")   # no generated ARXML declares this
    current = layout["current"]
    check = current_tree_check(current)
    targets = [f for f in check.findings if f["severity"] == "fail"]
    assert len(targets) == 2
    with plan_auto_fix(current, check) as fix:
        assert not fix.available
        assert any("not resolved by the generated ARXML" in str(b) for b in fix.blockers)
        assert not fix.fixes
        texts = {str(auto_fix_suggestion(f, fix)) for f in targets}
    assert "Auto Fix can fix this." not in texts
    assert main(["--check-current", str(current)]) == 1
    out = capsys.readouterr().out
    assert "Auto Fix: blocked" in out
    assert "Auto Fix can fix this." not in out


# --- (e) a ZIP is a temporary copy -------------------------------------------------

def test_zip_source_is_blocked_and_auto_fix_is_refused(codegen_layout, tmp_path, capsys):
    layout = codegen_layout()
    archive = tmp_path / "delivery.zip"
    with zipfile.ZipFile(archive, "w") as z:
        for path in layout["current"].rglob("*"):
            if path.is_file():
                z.write(path, "P/" + path.relative_to(layout["current"]).as_posix())
    assert main(["--check-current", str(archive)]) == 1
    out = capsys.readouterr().out
    assert "Auto Fix: blocked" in out and "temporary copy" in out
    with pytest.raises(SystemExit) as exit_info:
        main(["--check-current", str(archive), "--auto-fix"])
    assert exit_info.value.code == 2
    check = current_tree_check(layout["current"])
    assert not plan_auto_fix(layout["current"], check, writable=False).available


# --- (f) CURRENT changed between plan and apply ------------------------------------

def test_changed_current_refuses_to_write(codegen_layout):
    layout = codegen_layout()
    current = layout["current"]
    fix = plan_auto_fix(current, current_tree_check(current))
    assert fix.available
    path = code_file(layout)
    path.write_text(path.read_text(encoding="utf-8") + "\n/* edited */\n", encoding="utf-8")
    before = digest(current)
    with pytest.raises(AutoFixError) as error:
        apply_auto_fix(fix)
    assert "changed since Code Check" in str(error.value)
    assert error.value.result is None
    assert digest(current) == before


# --- CLI ---------------------------------------------------------------------------

def test_check_current_prints_the_fixability_line_and_never_writes(codegen_layout, capsys, tmp_path):
    layout = codegen_layout()
    before = digest(layout["current"])
    out_json = tmp_path / "out.json"
    assert main(["--check-current", str(layout["current"]), "--json", str(out_json)]) == 1
    out = capsys.readouterr().out
    assert "Auto Fix: available (1)" in out
    assert "Suggested fix: Auto Fix can fix this." in out
    assert "[FIX]" not in out and "[ADD]" not in out and "To apply" not in out
    assert digest(layout["current"]) == before
    doc = json.loads(out_json.read_text(encoding="utf-8"))
    assert doc["auto_fix"] == {"requested": False, "available": True, "applied": False,
                               "count": 1, "changed_files": [], "blockers": []}


def test_cli_auto_fix_applies_lists_files_and_exits_zero(codegen_layout, capsys, tmp_path):
    layout = codegen_layout()
    codegen_before = digest(layout["codegen"])
    out_json = tmp_path / "out.json"
    sarif = tmp_path / "out.sarif"
    assert main(["--check-current", str(layout["current"]), "--auto-fix",
                 "--json", str(out_json), "--sarif", str(sarif)]) == 0
    out = capsys.readouterr().out
    assert "Auto Fix applied: 1 codegen error(s) fixed; 2 ARXML file(s) changed:" in out
    assert "  arxml/Ctrl_component.arxml" in out
    assert "Code Check after Auto Fix:" in out
    assert "Consistency: PASS (exit: 0)" in out
    doc = json.loads(out_json.read_text(encoding="utf-8"))
    assert doc["exit_code"] == 0 and doc["current_check"]["status"] == "PASS"
    assert doc["auto_fix"]["changed_files"] == ["arxml/Ctrl_component.arxml",
                                                "arxml/Dict_interface.arxml"]
    results = json.loads(sarif.read_text(encoding="utf-8"))["runs"][0]["results"]
    assert not [r for r in results if r["level"] == "error"]
    assert digest(layout["codegen"]) == codegen_before     # the Source is never written


def test_cli_auto_fix_blocked_writes_nothing_and_keeps_exit_one(codegen_layout, capsys):
    layout = codegen_layout(c_version="1.77", arxml_version="1.76")
    before = digest(layout["current"])
    assert main(["--check-current", str(layout["current"]), "--auto-fix"]) == 1
    out = capsys.readouterr().out
    assert "Auto Fix: blocked" in out
    assert "regenerate the ARXML" in out
    assert "Auto Fix applied" not in out
    assert digest(layout["current"]) == before


def test_cli_auto_fix_write_failure_rolls_back_and_exits_two(codegen_layout, capsys, monkeypatch,
                                                              tmp_path):
    from compare_tool.arxml_handler import file_transaction

    layout = codegen_layout()
    before = digest(layout["current"])
    real = file_transaction.replace_file
    calls = []

    def failing(path, data):
        calls.append(path)
        if len(calls) == 2:
            raise OSError("disk full")
        return real(path, data)

    monkeypatch.setattr(file_transaction, "replace_file", failing)
    out_json = tmp_path / "out.json"
    assert main(["--check-current", str(layout["current"]), "--auto-fix",
                 "--json", str(out_json)]) == 2
    err = capsys.readouterr().err
    assert "AUTO FIX FAILED" in err and "Nothing was written." in err
    assert digest(layout["current"]) == before
    # the machine output still records the run: a missing file would look
    # like a crash
    doc = json.loads(out_json.read_text(encoding="utf-8"))
    assert doc["exit_code"] == 2
    assert doc["auto_fix"]["applied"] is False
    assert "disk full" in doc["auto_fix"]["error"]


@pytest.mark.parametrize("argv", [["--auto-fix"], ["old", "new", "--auto-fix"]])
def test_auto_fix_requires_check_current(argv):
    with pytest.raises(SystemExit) as exit_info:
        main(argv)
    assert exit_info.value.code == 2


def test_codegen_output_inside_current_still_fixes(codegen_layout):
    layout = codegen_layout()
    inner = layout["current"] / "build"
    shutil.move(str(layout["codegen"]), str(inner))
    check = current_tree_check(layout["current"])
    with plan_auto_fix(layout["current"], check) as fix:
        assert fix.available, fix.blockers
