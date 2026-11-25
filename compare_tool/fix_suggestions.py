"""Remediation guidance and Auto Fix for CURRENT checks.

Auto Fix (``plan_auto_fix`` / ``apply_auto_fix`` / ``undo_auto_fix``) is the one
engine behind the Code Check button and ``--auto-fix``. Writing needs lxml."""

from __future__ import annotations

import hashlib
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from . import consistency
from .messages import Message
from .scanner import list_files


_ADDITIVE = {"NO_MATCHING_PORT_DATAELEMENT", "MISSING_ACCESS_POINT_IN_ARXML"}
_GUIDANCE = {
    "ACCESS_MODE_MISMATCH": "Align the runnable access mode in the model and regenerate C and ARXML.",
    "INCONSISTENT_ARXML_ACCESS_MODE": "Use a coherent ARXML set with consistent access modes and regenerate.",
    "FORBIDDEN_RTE_API": "Change the model access that generates this API, then regenerate and recheck.",
    "FORBIDDEN_FUNCTION": "Remove or replace the prohibited call where code is generated, then regenerate.",
    "NVM_PACKAGE": "Map the NvM interface to an allowed package in the AUTOSAR configuration and regenerate.",
    "DEM_PACKAGE": "Map the DEM interface to an allowed package in the AUTOSAR configuration and regenerate.",
    "ORPHAN_ACCESS": "Check the scan scope, runnable mapping and generated artifacts for this access.",
    "CONSISTENCY_SCAN_ERROR": "Correct the input read or parse error and rerun Code Check.",
    "CONSISTENCY_INPUT_INCOMPLETE": "Supply the missing generated inputs and rerun Code Check.",
    "RUNNABLE_NOT_RESOLVED": "Resolve the runnable mapping using its full AUTOSAR path, then recheck.",
    "AMBIGUOUS_PORT_DATAELEMENT": "Resolve the ambiguous Port/DataElement mapping and recheck.",
}


def finding_key(finding):
    return tuple(finding.get(key) for key in (
        "reason", "call", "runnable", "swc", "arxml_file", "file",
        "port", "data_element", "port_ref", "data_ref", "interface",
    ))


def fail_counts(check):
    return Counter(finding_key(item) for item in check.findings if item["severity"] == "fail")


def candidate(finding):
    return (finding.get("severity") == "fail" and finding["reason"] in _ADDITIVE
            and bool(finding.get("runnable") and finding.get("call")))


@dataclass
class FixAssessment:
    status: Message
    plan: Any = None
    related: dict[tuple, tuple[int, ...]] = field(default_factory=dict)
    # automatic inputs (fix_sources.FixSources) and per-finding explanations
    sources: Any = None
    messages: dict[tuple, Message] = field(default_factory=dict)


def suggestion(finding, assessment=None) -> Message | None:
    reason = finding["reason"]
    if candidate(finding):
        if assessment and finding_key(finding) in assessment.related:
            return Message("Auto Fix can fix this.")
        if assessment and finding_key(finding) in assessment.messages:
            return assessment.messages[finding_key(finding)]
        if assessment:
            return assessment.status
        return Message("Auto Fix needs a working CURRENT folder and its generated ARXML.")
    if reason in _ADDITIVE:
        if not finding.get("runnable"):
            return Message("Resolve the runnable ownership before attempting an ARXML repair.")
        return Message("Compare the missing declaration against the generated Source ARXML.")
    if reason in _GUIDANCE:
        return Message(_GUIDANCE[reason])
    return None


def _operation_matches(operation, access, master_rel):
    record = operation.record
    if record.Category == "RunnableAccess":
        if (master_rel / record.TargetFile).as_posix() != access.source_file:
            return False
        from .arxml_handler.arxml_parser import descendants

        ports = descendants(operation.source, "PORT-PROTOTYPE-REF")
        data = descendants(operation.source, "TARGET-DATA-PROTOTYPE-REF")
        return (operation.parent_path == access.runnable
                and consistency._ARXML_ACCESS_CONTAINERS[operation.container] == (access.direction, access.access_mode)
                and len(ports) == len(data) == 1
                and (ports[0].text or "").strip() == access.port_ref
                and (data[0].text or "").strip() == access.data_ref)
    if record.Category == "Port":
        return record.ObjectPath == access.port_ref
    if record.Category == "DataElement":
        return record.ObjectPath == access.data_ref
    if record.Category == "Interface":
        return record.ObjectPath == access.data_ref.rpartition("/")[0]
    return False


def assess_fix(root, master, source, original, config=None, exclude=(), ignore=None,
               *, plan=None, xsd=None) -> FixAssessment:
    """Validate the complete plan and prove the exact finding disappears on a copy."""
    def blocked(template, *values):
        return FixAssessment(Message(template, *values))

    targets = [finding for finding in original.findings if candidate(finding)]
    if not targets or original.exit_code == 2:
        return blocked("Resolve the Code Check blockers before attempting an ARXML repair.")
    try:
        from .arxml_handler import scan
        from .arxml_handler.arxml_parser import PatcherError
        from .arxml_handler.patch_engine import prepare_patch
    except ImportError:
        return blocked("ARXML repair requires lxml. Install codegen-compare-tool[arxml].")
    try:
        root, master, source = Path(root).resolve(), Path(master), Path(source)
        try:
            master_rel = master.resolve().relative_to(root)
        except ValueError:
            return blocked("Master must be a folder in the checked CURRENT tree.")
        if plan is None:
            plan = scan(master, source)
        elif plan.master.folder != master.resolve() or plan.source.folder != source.resolve():
            return blocked("The repair inputs changed. Run Code Check again.")
        if not plan.valid:
            blockers = plan.errors + [
                "{}: {}".format(row.ObjectPath, row.Reason)
                for row in plan.records if row.Action in {"CONFLICT", "UNSUPPORTED"}
            ]
            return blocked("ARXML preflight blocked: {}", "; ".join(blockers))
        if not plan.operations:
            return blocked("Source ARXML has no supported additions for this Master.")
        prepared, changed, _report = prepare_patch(plan, xsd)

        with TemporaryDirectory(prefix="codegen-fix-") as temporary:
            staged = Path(temporary)
            arxml = set()
            for rel in sorted(list_files(root)):
                suffix = Path(rel).suffix.lower()
                if suffix not in {".c", ".arxml"} or consistency._matches(rel, exclude):
                    continue
                destination = staged / rel
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes((root / rel).read_bytes())
                if suffix == ".arxml":
                    arxml.add(rel)
            before = consistency.current_tree_check(staged, config, exclude, ignore)
            if before.exit_code == 2 or fail_counts(before) != fail_counts(original):
                return blocked("CURRENT changed since Code Check. Run it again before previewing a repair.")
            for rel in changed:
                name = (master_rel / rel).as_posix()
                if consistency._matches(name, exclude):
                    continue
                destination = staged / name
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(prepared.documents[rel].original)
                arxml.add(name)
            after = consistency.current_tree_check(staged, config, exclude, ignore)
            remaining = fail_counts(after)
            if after.exit_code == 2 or remaining - fail_counts(before):
                return blocked("The proposed patch introduces a new Code Check failure.")
            accesses, runnables, errors, _, _ = consistency._parse_arxml(staged, sorted(arxml))
            if errors:
                return blocked("Code Check could not verify the proposed ARXML output.")
        # A failure may disappear because the checker skipped or waived the
        # call after the patch (for example, a new ambiguous port/data pair).
        # Such a result is not evidence that the call was fixed.
        uncovered = {item.get("call") for item in after.ignored_items + after.skipped_accesses
                     + after.exemptions + after.skipped_findings}
        related = {}
        for finding in targets:
            key = finding_key(finding)
            runnable = finding["runnable"]
            definitions = runnables.get(runnable, [])
            call = finding["call"]
            if remaining[key] or call in uncovered or not definitions:
                continue
            resolved = [
                access for access in accesses
                if access.runnable == runnable
                and (access.direction, access.access_mode) == consistency._expected_access(call.api_type)
                and consistency._api_matches_access(call, access, definitions)
                and (not finding.get("arxml_file") or access.source_file == finding["arxml_file"])
                and (not finding.get("port_ref") or access.port_ref == finding["port_ref"])
                and (not finding.get("data_ref") or access.data_ref == finding["data_ref"])
            ]
            if len({(a.port_ref, a.data_ref) for a in resolved}) != 1:
                continue
            indices = tuple(i for i, op in enumerate(plan.operations)
                            if any(_operation_matches(op, access, master_rel) for access in resolved))
            if indices:
                related[key] = indices
        return FixAssessment(
            Message("The proposed additions do not resolve this finding."), plan if related else None, related
        )
    except (OSError, ValueError, PatcherError) as exc:
        return blocked("ARXML repair could not be verified: {}", exc)


def assess_auto_fix(root, original, config=None, exclude=(), ignore=None, *,
                    codegen_root='', xsd=None) -> FixAssessment:
    """``assess_fix`` with Master and Source found from the generated-code layout.

    The returned ``sources`` owns a staged copy of the generated ARXML; the
    caller closes it once no plan or write uses it any more. It is closed here
    already when no plan came out of the assessment."""
    targets = [finding for finding in original.findings if candidate(finding)]
    if not targets or original.exit_code == 2:
        return FixAssessment(Message("Resolve the Code Check blockers before attempting an ARXML repair."))
    try:
        from .arxml_handler import scan  # noqa: F401  -- lxml is needed to plan at all
    except ImportError:
        return FixAssessment(Message("ARXML repair requires lxml. Install codegen-compare-tool[arxml]."))
    from .fix_sources import detect_fix_sources

    sources = detect_fix_sources(root, original, exclude, codegen_root=codegen_root)
    try:
        messages = sources.messages()
        if sources.problem is not None or sources.staged is None or sources.master is None:
            sources.close()
            status = sources.problem or next(iter(messages.values()), None) or Message(
                "No generated ARXML matches the code.")
            return FixAssessment(status, sources=sources, messages=messages)
        result = assess_fix(root, sources.master, sources.staged, original, config, exclude, ignore, xsd=xsd)
    except BaseException:
        sources.close()
        raise
    result.sources, result.messages = sources, messages
    if result.plan is None:
        sources.close()
    return result


# --- Auto Fix: one all-or-nothing repair of every codegen FAIL ----------------


class AutoFixError(Exception):
    """Auto Fix refused or failed to write. ``result`` keeps the patch
    transaction when one started (``can_revert`` tells whether a recovery is
    needed); it is None when nothing was written."""

    def __init__(self, message, result=None):
        super().__init__(str(message))
        self.message = message
        self.result = result


@dataclass(eq=False)
class AutoFix:
    """What Auto Fix would do for one Code Check result.

    ``available`` only when every codegen FAIL is resolved by a validated plan
    whose copy-check shows no new FAIL; otherwise ``blockers`` say why, one per
    cause. ``count`` is the number of codegen FAILs it fixes. Close it (or use
    it as a context manager) once no apply will follow: it owns a staged copy
    of the generated ARXML."""
    root: Path
    available: bool = False
    count: int = 0
    blockers: list = field(default_factory=list)
    targets: tuple = ()
    assessment: Any = None
    xsd: Any = None
    exclude: tuple = ()
    fingerprint: Any = None

    @property
    def fixes(self):
        """Finding keys Auto Fix resolves -- the rows a UI marks fixable."""
        return frozenset(self.targets) if self.available else frozenset()

    def close(self):
        sources = self.assessment.sources if self.assessment is not None else None
        if sources is not None:
            sources.close()

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()

    def summary(self) -> Message:
        """The one fixability line every front end shows."""
        if self.available:
            return Message("Auto Fix: available ({})", self.count)
        if not self.blockers:
            return Message("Auto Fix: no codegen errors to fix")
        return Message("Auto Fix: blocked")


def auto_fix_suggestion(finding, fix=None) -> Message | None:
    """Per-finding guidance that agrees with the all-or-nothing Auto Fix
    decision: a finding is "fixable" only when the whole fix is available, and
    a blocked fix never reads as fixable on any one row."""
    if fix is None or not candidate(finding):
        return suggestion(finding)
    key = finding_key(finding)
    if key in fix.fixes:
        return Message("Auto Fix can fix this.")
    assessment = fix.assessment
    if assessment is not None and key in assessment.messages:
        return assessment.messages[key]
    if fix.blockers:
        return Message("Auto Fix is blocked; see the reason on the Auto Fix line.")
    return suggestion(finding)


def codegen_failures(check):
    """The findings Auto Fix is all-or-nothing over: codegen errors at FAIL.
    Rule violations never block it and are never touched; a WARN codegen
    finding does not block it either."""
    return [f for f in check.findings
            if f.get("category") == consistency.CODEGEN and f.get("severity") == "fail"]


def _fingerprint(root, exclude):
    """Content of every CURRENT file Code Check reads, so a write can refuse
    when the folder changed after the plan was made."""
    digest = hashlib.sha256()
    for rel in sorted(list_files(root)):
        if Path(rel).suffix.lower() not in {".c", ".arxml"} or consistency._matches(rel, exclude):
            continue
        digest.update(rel.encode("utf-8") + b"\0")
        digest.update((Path(root) / rel).read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def plan_auto_fix(root, check, config=None, exclude=(), ignore=None, *,
                  codegen_root="", xsd=None, writable=True) -> AutoFix:
    """Decide Auto Fix for ``check`` without writing anything.

    The same function backs the GUI button, ``--check-current`` (which prints
    :meth:`AutoFix.summary` and the blockers) and ``--auto-fix``."""
    root = Path(root).resolve()
    exclude = tuple(exclude)
    fix = AutoFix(root, xsd=xsd or None, exclude=exclude)
    if check.exit_code == 2:
        fix.blockers.append(Message("Code Check is incomplete; fix the input errors first."))
        return fix
    targets = codegen_failures(check)
    fix.targets = tuple(finding_key(f) for f in targets)
    if not targets:
        return fix
    if not writable:
        fix.blockers.append(Message(
            "CURRENT is a temporary copy (ZIP or Git revision); Auto Fix only writes to a folder."))
        return fix
    manual = [f for f in targets if not candidate(f)]
    if manual:
        fix.blockers.append(Message(
            "{} codegen error(s) cannot be fixed automatically; regenerate the code.", len(manual)))
        return fix
    try:
        from .arxml_handler import scan  # noqa: F401  -- lxml is needed to plan at all
    except ImportError:
        fix.blockers.append(Message("Auto Fix requires lxml. Install codegen-compare-tool[arxml]."))
        return fix
    try:
        fix.fingerprint = _fingerprint(root, exclude)
    except OSError as exc:
        fix.blockers.append(Message("CURRENT could not be read: {}", exc))
        return fix
    assessment = assess_auto_fix(root, check, config, exclude, ignore, codegen_root=codegen_root, xsd=xsd)
    fix.assessment = assessment
    if assessment.plan is None:
        seen = set()
        for message in [assessment.status] + list(assessment.messages.values()):
            if message is not None and str(message) not in seen:
                seen.add(str(message))
                fix.blockers.append(message)
        return fix
    unresolved = [f for f in targets if finding_key(f) not in assessment.related]
    if unresolved:
        fix.blockers.append(Message(
            "{} codegen error(s) are not resolved by the generated ARXML; regenerate the code.",
            len(unresolved)))
        fix.close()
        return fix
    fix.available, fix.count = True, len(targets)
    return fix


def apply_auto_fix(fix: AutoFix):
    """Write the validated plan of an available Auto Fix into CURRENT.

    Re-verifies first: CURRENT (C and ARXML) must be byte-identical to when the
    plan was made, and the patch engine re-checks Master and the staged Source.
    The write is one transaction -- an ordinary failure rolls every file back.
    Returns the transaction record for :func:`undo_auto_fix`; raises
    :class:`AutoFixError` (nothing written, or rolled back, unless its
    ``result.can_revert`` says a recovery is needed)."""
    if not fix.available or fix.assessment is None or fix.assessment.plan is None:
        raise AutoFixError(Message("Auto Fix is not available for this result."))
    try:
        try:
            unchanged = _fingerprint(fix.root, fix.exclude) == fix.fingerprint
        except OSError as exc:
            raise AutoFixError(Message("CURRENT could not be read: {}", exc)) from exc
        if not unchanged:
            raise AutoFixError(Message("CURRENT changed since Code Check. Run Code Check again."))
        from .arxml_handler import apply_patch
        from .arxml_handler.arxml_parser import PatcherError
        from .arxml_handler.file_transaction import TransactionError

        try:
            return apply_patch(fix.assessment.plan, fix.xsd)
        except TransactionError as exc:
            raise AutoFixError(Message("Auto Fix could not write: {}", exc), exc.result) from exc
        except (PatcherError, OSError, ValueError) as exc:
            raise AutoFixError(Message("Auto Fix could not write: {}", exc)) from exc
    finally:
        # a plan is used once: the next attempt plans again from a new check
        fix.close()
        fix.available = False


def changed_files(result, root):
    """CURRENT-relative POSIX paths of the files an Auto Fix wrote."""
    root = Path(root).resolve()
    out = []
    for rel in result.changed_files:
        path = (Path(result.master_folder) / rel).resolve()
        try:
            out.append(path.relative_to(root).as_posix())
        except ValueError:
            out.append(path.as_posix())
    return sorted(out)


def undo_auto_fix(result):
    """Restore the bytes and timestamps the last Auto Fix replaced."""
    from .arxml_handler import revert_patch
    from .arxml_handler.arxml_parser import PatcherError

    try:
        return revert_patch(result)
    except (PatcherError, OSError) as exc:
        raise AutoFixError(Message("Undo failed: {}", exc), result) from exc
