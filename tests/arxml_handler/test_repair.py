"""Exercise the checker, read-only evaluation, and explicit write entry points."""

import os
import subprocess
import threading
import sys
import time
from pathlib import Path

import pytest

from compare_tool.arxml_handler import apply_patch, revert_patch
from compare_tool.consistency import current_tree_check
from compare_tool.fix_suggestions import assess_fix, finding_key, suggestion
from compare_tool.main import main, viewer_requested
from conftest import access, component, document, element


EXPLICIT_READ = "DATA-RECEIVE-POINT-BY-ARGUMENTS"


def create_case(inputs, *, mode=EXPLICIT_READ, extra=""):
    master, source, _ = inputs(
        source_elements=element(),
        master_component=component(),
        source_component=component(accesses=access(mode) + extra),
    )
    (master / "code.c").write_text("void Run(void) { Rte_Read_RPort_New(); }", encoding="utf-8")
    return master, source


def snapshot(folder):
    return {path.relative_to(folder): (path.read_bytes(), path.stat().st_mtime_ns)
            for path in folder.rglob("*") if path.is_file()}


def test_verified_repair_and_undo_preserve_source(inputs):
    master, source = create_case(inputs)
    original = current_tree_check(master)
    finding = original.findings[0]
    assert finding["reason"] == "NO_MATCHING_PORT_DATAELEMENT"
    assert "needs a working CURRENT folder" in suggestion(finding)
    before_master, before_source = snapshot(master), snapshot(source)

    result = assess_fix(master, master, source, original)
    assert result.plan, result.status
    indices = result.related[finding_key(finding)]
    assert {result.plan.operations[i].record.Category for i in indices} == {
        "DataElement", "RunnableAccess",
    }
    assert snapshot(master) == before_master
    assert snapshot(source) == before_source
    patch = apply_patch(result.plan)
    assert current_tree_check(master).status == "PASS"
    revert_patch(patch)
    assert current_tree_check(master).exit_code == 1
    assert snapshot(master) == before_master
    assert snapshot(source) == before_source


def test_nested_master_repairs_exact_runnable_definition(inputs):
    master, source = create_case(inputs)
    current = master.parent / "current"
    current.mkdir()
    destination = current / "Master"
    master.rename(destination)
    peer = current / "Peer"
    peer.mkdir()
    (peer / "generated.arxml").write_text(document(component(accesses=access(EXPLICIT_READ))),
                                          encoding="utf-8")
    # Isolate the missing runnable access: the Master already has the data element.
    (destination / "interfaces.arxml").write_bytes(
        (source / "different-names" / "source.ARXML").read_bytes())
    original = current_tree_check(current)
    missing = next(f for f in original.findings if f["reason"] == "MISSING_ACCESS_POINT_IN_ARXML")
    assert missing["arxml_file"] == "Master/component.arxml"
    assert missing["port_ref"] == "/Pkg/Swc/RPort"
    assessed = assess_fix(current, destination, source, original)
    assert assessed.plan, assessed.status
    assert finding_key(missing) in assessed.related
    apply_patch(assessed.plan)
    assert current_tree_check(current).status == "PASS"


def test_wrong_mode_and_changed_current_do_not_get_fix(inputs):
    master, source = create_case(inputs, mode="DATA-READ-ACCESSS")
    original = current_tree_check(master)
    bad_mode = assess_fix(master, master, source, original)
    assert not bad_mode.plan
    assert "new Code Check failure" in bad_mode.status
    (master / "code.c").write_text("void Run(void) { Rte_Read_RPort_Other(); }", encoding="utf-8")
    changed = assess_fix(master, master, source, original)
    assert not changed.plan
    assert "CURRENT changed" in changed.status


def test_preview_blocks_duplicate_and_outside_master(inputs):
    master, source = create_case(inputs)
    original = current_tree_check(master)
    outside = assess_fix(master, source, master, original)
    assert "must be a folder in" in outside.status
    (source / "duplicate.arxml").write_bytes((source / "component.arxml").read_bytes())
    duplicate = assess_fix(master, master, source, original)
    assert not duplicate.plan
    assert "preflight blocked" in duplicate.status


def test_cli_without_site_packages_keeps_code_check(inputs):
    master, _source = create_case(inputs)
    before = snapshot(master)
    for extra in ([], ["--auto-fix"]):
        args = ["--check-current", str(master)] + extra
        assert not viewer_requested(args)
        code = subprocess.run([sys.executable, "-S", "-m", "compare_tool"] + args,
                              capture_output=True, text=True)
        assert code.returncode == 1, code.stderr
        assert "Auto Fix: blocked" in code.stdout
        assert "requires lxml" in code.stdout
    assert snapshot(master) == before


@pytest.mark.parametrize("argv", [
    ["--arxml-handler", "--master", "m", "--source", "s"],
    ["--check-current", ".", "--fix-auto"],
    ["--check-current", ".", "--fix-master", "m", "--fix-source", "s"],
    ["--check-current", ".", "--fix-stage", "x"],
])
def test_removed_handler_flags_are_usage_errors(argv):
    with pytest.raises(SystemExit) as exit_info:
        main(argv)
    assert exit_info.value.code == 2


@pytest.mark.parametrize("reason", ["ACCESS_MODE_MISMATCH", "INCONSISTENT_ARXML_ACCESS_MODE",
                                   "FORBIDDEN_RTE_API", "FORBIDDEN_FUNCTION", "NVM_PACKAGE",
                                   "DEM_PACKAGE", "ORPHAN_ACCESS", "CONSISTENCY_SCAN_ERROR",
                                   "CONSISTENCY_INPUT_INCOMPLETE", "RUNNABLE_NOT_RESOLVED",
                                   "AMBIGUOUS_PORT_DATAELEMENT"])
def test_guidance_available_without_plan(reason):
    assert suggestion({"reason": reason})


@pytest.mark.skipif(not os.environ.get("CODEGEN_TEST_EXE"), reason="requires a built Windows EXE")
def test_frozen_auto_fix_includes_lxml(codegen_layout):
    layout = codegen_layout()
    proc = subprocess.run([os.environ["CODEGEN_TEST_EXE"], "--check-current",
                           str(layout["current"]), "--auto-fix"],
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "Auto Fix applied" in proc.stdout
    assert current_tree_check(layout["current"]).status == "PASS"


def _window(tmp_path, name):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    pytest.importorskip("PySide6")
    from compare_tool.config import SettingsStore
    from PySide6.QtWidgets import QApplication

    from compare_tool.qtviewer.app import MainWindow

    app = QApplication.instance() or QApplication([])
    window = MainWindow(settings=SettingsStore(tmp_path / (name + ".yaml")))
    window.show()
    page = window.code_check

    def wait_for(predicate, timeout=20):
        deadline = time.monotonic() + timeout
        while not predicate():
            app.processEvents()
            assert time.monotonic() < deadline, (page.status.text(), page.summary.text(),
                                                  page.fix_status.text())
            time.sleep(0.01)

    def settled():
        # the Auto Fix decision follows every check: wait for it too
        return (page.check is not None and not page.is_running() and page.fix_worker is None
                and page.write_worker is None and page.auto_fix is not None)

    return app, window, page, wait_for, settled


def _run(page, wait_for, settled, source):
    page.set_source(str(source))
    wait_for(settled)


def test_qt_auto_fix_apply_undo_and_recheck(codegen_layout, tmp_path):
    app, window, page, wait_for, settled = _window(tmp_path, "gui.ini")
    layout = codegen_layout()
    codegen_before = snapshot(layout["codegen"])
    before = snapshot(layout["current"])
    staged = []
    try:
        # one writer, two buttons: no repair panel, no Handler window, no Tools
        assert not hasattr(page, "repair_panel") and not hasattr(page, "fix_panel")
        assert not hasattr(window, "arxml_handler") and not hasattr(window, "fix_dock")
        assert "Tools" not in [a.text().replace("&", "") for a in window.menuBar().actions()]
        window.views.setCurrentWidget(page)
        _run(page, wait_for, settled, layout["current"])
        assert page.check.status == "FAIL"
        assert page.auto_fix_button.isEnabled()
        assert page.auto_fix_button.text() == "Auto Fix (1)"
        assert not page.undo_button.isEnabled()
        # the row Auto Fix fixes carries the mark, with the four columns
        row = page.findings.topLevelItem(0)
        assert row.data(0, page._FIXABLE) is True
        # its reason follows the decision as soon as it arrives (no rebuild)
        assert "Auto Fix can fix this." in row.toolTip(0)
        assert [page.findings.headerItem().text(i) for i in range(4)] ==             ["Result", "Type", "Problem", "Location"]
        # no plan table, no paths: Master and Source stay out of the UI
        assert str(layout["master"]) not in page.fix_status.text()
        staged.append(page.auto_fix.assessment.sources.staged)
        window._apply_preferences(window._prefs._replace(language="vi", theme="dark"))
        assert page.undo_button.text() == "Hoàn tác"
        assert not page.grab().isNull()
        window._apply_preferences(window._prefs._replace(language="en", theme="light"))

        page.auto_fix_button.click()
        assert page.writing and not page.auto_fix_button.isEnabled()
        assert not window.compare_page.isEnabled()
        wait_for(lambda: settled() and page.check.status == "PASS")
        assert window.compare_page.isEnabled()
        assert "1 resolved" in page.summary.text()
        assert page.undo_button.isEnabled()
        assert not page.auto_fix_button.isEnabled() and page.auto_fix_button.text() == "Auto Fix"
        assert "Auto Fix changed 2 ARXML file(s)." in page.fix_status.text()
        assert snapshot(layout["current"]) != before

        page.undo_button.click()
        wait_for(lambda: settled() and page.check.status == "FAIL")
        assert "1 new FAIL" in page.summary.text()
        assert not page.undo_button.isEnabled()
        assert page.auto_fix_button.text() == "Auto Fix (1)"
        assert {k: v[0] for k, v in snapshot(layout["current"]).items()} == \
            {k: v[0] for k, v in before.items()}
        staged.append(page.auto_fix.assessment.sources.staged)
    finally:
        wait_for(lambda: page.write_worker is None and page.fix_worker is None
                 and not page.is_running())
        window.close()
        app.processEvents()
    assert staged and not any(path and Path(path).exists() for path in staged)
    assert snapshot(layout["codegen"]) == codegen_before


def test_qt_blocked_auto_fix_says_why_and_writes_nothing(codegen_layout, tmp_path):
    app, window, page, wait_for, settled = _window(tmp_path, "blocked.ini")
    layout = codegen_layout(c_version="1.77", arxml_version="1.76")
    before = snapshot(layout["current"])
    try:
        _run(page, wait_for, settled, layout["current"])
        assert page.check.status == "FAIL"
        assert not page.auto_fix_button.isEnabled()
        assert "regenerate the ARXML" in page.auto_fix_button.toolTip()
        assert page.fix_status.text().startswith("Auto Fix: blocked: ")
        assert not any(page.findings.topLevelItem(i).data(0, page._FIXABLE)
                       for i in range(page.findings.topLevelItemCount()))
        item = page.findings.topLevelItem(0)
        page.findings.setCurrentItem(item)
        assert "Auto Fix can fix this" not in page.selected_reason()
    finally:
        window.close()
        app.processEvents()
    assert snapshot(layout["current"]) == before


def test_qt_zip_source_never_offers_auto_fix(codegen_layout, tmp_path):
    import zipfile

    app, window, page, wait_for, settled = _window(tmp_path, "zip.ini")
    layout = codegen_layout()
    archive = tmp_path / "delivery.zip"
    with zipfile.ZipFile(archive, "w") as z:
        for path in layout["current"].rglob("*"):
            if path.is_file():
                z.write(path, "P/" + path.relative_to(layout["current"]).as_posix())
    try:
        from compare_tool.sources import ZIP, OpenRequest, SourceSpec

        # the window unpacks the ZIP into its scratch; the checker reads that folder
        window.open_sources(OpenRequest(SourceSpec(ZIP, str(archive))))
        wait_for(settled)
        assert page.check.status == "FAIL"
        assert not page.auto_fix_button.isEnabled()
        assert "temporary copy" in page.auto_fix_button.toolTip()
    finally:
        window.close()
        app.processEvents()


def test_qt_write_blocks_other_work_and_recovery_keeps_undo(codegen_layout, tmp_path, monkeypatch):
    from compare_tool.arxml_handler import file_transaction

    app, window, page, wait_for, settled = _window(tmp_path, "recovery.ini")
    layout = codegen_layout()
    before = snapshot(layout["current"])
    _run(page, wait_for, settled, layout["current"])
    assert page.auto_fix_button.isEnabled()
    entered, release = threading.Event(), threading.Event()
    real_write = file_transaction._write_state
    calls = []

    def fail_during_apply(path, state):
        calls.append(path)
        if len(calls) == 1:
            entered.set()
            if not release.wait(10):
                raise TimeoutError("test did not release the writer")
            return real_write(path, state)
        raise OSError("injected write failure")

    try:
        monkeypatch.setattr(file_transaction, "_write_state", fail_during_apply)
        page.auto_fix_button.click()
        wait_for(entered.is_set)
        # while it writes: Compare, a new check and closing all wait
        assert not window.compare_page.isEnabled()
        assert not page.can_run() and not window.act_run.isEnabled()
        assert not window.close()
        release.set()
        wait_for(lambda: page.write_worker is None and window.isEnabled())
        # rollback failed too: Undo is the way back, and closing shows it
        assert page.undo_record is not None and page.undo_record.state == "recovery_required"
        wait_for(settled)
        assert page.undo_button.isEnabled()
        assert not window.close()
        assert window.views.currentWidget() is page
        wait_for(settled)
        assert page.undo_button.isEnabled()

        monkeypatch.setattr(file_transaction, "_write_state", real_write)
        page.undo_button.click()
        wait_for(lambda: settled() and page.undo_record is None)
        assert {k: v[0] for k, v in snapshot(layout["current"]).items()} == \
            {k: v[0] for k, v in before.items()}
        assert window.close()
    finally:
        release.set()
        wait_for(lambda: page.write_worker is None)
        window.close()
        app.processEvents()


def test_qt_settings_change_during_a_write_does_not_break_it(codegen_layout, tmp_path, monkeypatch):
    from compare_tool.arxml_handler import file_transaction

    app, window, page, wait_for, settled = _window(tmp_path, "during.ini")
    layout = codegen_layout()
    _run(page, wait_for, settled, layout["current"])
    entered, release = threading.Event(), threading.Event()
    real_write = file_transaction._write_state

    def slow_write(path, state):
        entered.set()
        release.wait(10)
        return real_write(path, state)

    try:
        monkeypatch.setattr(file_transaction, "_write_state", slow_write)
        staged = page.auto_fix.assessment.sources.staged
        page.auto_fix_button.click()
        wait_for(entered.is_set)
        # nothing that would change the source runs while it writes
        assert not window.act_open.isEnabled() and not window.act_run.isEnabled()
        # a Settings change (or any invalidation) must not delete the staged
        # Source the writer still reads
        page.invalidate_check()
        page.repair_settings_changed()
        assert staged.exists()
        release.set()
        wait_for(lambda: settled() and page.check.status == "PASS")
        assert window.act_open.isEnabled()
        assert page.undo_button.isEnabled()
        assert not staged.exists()
    finally:
        release.set()
        wait_for(lambda: page.write_worker is None)
        window.close()
        app.processEvents()


def test_qt_undo_restores_the_folder_it_wrote_even_after_another_check(codegen_layout, tmp_path):
    import shutil

    app, window, page, wait_for, settled = _window(tmp_path, "undo.ini")
    layout = codegen_layout()
    other = tmp_path / "other"
    shutil.copytree(str(layout["work"]), str(other))
    before = {k: v[0] for k, v in snapshot(layout["current"]).items()}
    written = []
    page.written.connect(written.append)
    try:
        _run(page, wait_for, settled, layout["current"])
        page.auto_fix_button.click()
        wait_for(lambda: settled() and page.check.status == "PASS")
        # another CURRENT is checked; Undo still belongs to the first one
        _run(page, wait_for, settled, other / "Delivery" / "P")
        assert page.undo_button.isEnabled()
        page.undo_button.click()
        wait_for(lambda: settled() and page.undo_record is None)
        assert {k: v[0] for k, v in snapshot(layout["current"]).items()} == before
        assert [Path(w).resolve() for w in written] == [layout["master"].resolve()] * 2
        # the restored folder is shown again, with a current (not stale) result
        assert Path(page.context.source) == layout["current"].resolve()
        assert Path(page.source_path) == layout["current"].resolve()
        assert page.check.status == "FAIL"
    finally:
        wait_for(lambda: page.write_worker is None and page.fix_worker is None
                 and not page.is_running())
        window.close()
        app.processEvents()


def test_qt_close_while_planning_waits_and_cleans_up(codegen_layout, tmp_path, monkeypatch):
    from compare_tool import fix_suggestions

    app, window, page, wait_for, settled = _window(tmp_path, "close.ini")
    layout = codegen_layout()
    started, release = threading.Event(), threading.Event()
    real = fix_suggestions.assess_auto_fix
    holder = []

    def slow_assess(*args, **kwargs):
        result = real(*args, **kwargs)
        holder.append(result)
        started.set()
        release.wait(10)
        return result

    monkeypatch.setattr(fix_suggestions, "assess_auto_fix", slow_assess)
    page.set_source(str(layout["current"]))
    try:
        wait_for(started.is_set)
        assert page.fix_worker is not None
        assert not window.close()          # waits for the plan
        release.set()
        wait_for(lambda: not window.isVisible())
    finally:
        release.set()
        app.processEvents()
    staged = holder[0].sources.staged
    assert staged is not None and not Path(staged).exists()
