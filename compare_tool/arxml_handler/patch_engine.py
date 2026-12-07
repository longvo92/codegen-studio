"""Validate accepted additions in memory before updating Master in place."""

from __future__ import annotations


import copy
from pathlib import Path

from .paths import is_within

from lxml import etree as ET

from .arxml_parser import NS, Dataset, Document, PatcherError, child, semantic, tag
from .diff_engine import Plan, compare
from .file_transaction import PatchResult, commit_changes
from .file_transaction import revert_patch as revert_patch
from .schema_profile import ACCESS_CONTAINERS, ORDER
from .validator import check_access, check_dependencies, check_order, validate_xsd


def _append(parent: ET._Element, node: ET._Element, index: int | None = None) -> None:
    """Match existing indentation without reformatting the Master tree."""
    elems = [n for n in parent if tag(n)]
    closing = elems[-1].tail if elems else parent.text
    sibling = elems[-2].tail if len(elems) > 1 else parent.text
    if not sibling or sibling.strip():
        depth = len(list(parent.iterancestors())) + 1
        sibling = "\n" + "    " * depth
    if not closing or closing.strip():
        closing = "\n" + "    " * len(list(parent.iterancestors()))
    if index is None or index >= len(parent):
        if len(parent):
            parent[-1].tail = sibling
        else:
            parent.text = sibling
        node.tail = closing
        parent.append(node)
    else:
        if index == 0:
            parent.text = sibling
        else:
            parent[index - 1].tail = sibling
        node.tail = sibling
        parent.insert(index, node)


def _container(parent: ET._Element, name: str) -> tuple[ET._Element, bool]:
    existing = child(parent, name)
    if existing is not None:
        return existing, False
    error = check_order(parent)
    if error:
        raise PatcherError(error)
    order = ORDER[tag(parent)]
    index = next(
        (i for i, n in enumerate(parent) if tag(n) and order.index(tag(n)) > order.index(name)),
        len(parent),
    )
    new = ET.Element(f"{{{NS}}}{name}")
    _append(parent, new, index)
    return new, True


def _serialize(document: Document) -> bytes:
    raw = ET.tostring(
        document.tree,
        encoding=document.tree.docinfo.encoding or "UTF-8",
        xml_declaration=document.original.lstrip().startswith(b"<?xml"),
        pretty_print=False,
    )
    if document.original.endswith(b"\n") and not raw.endswith(b"\n"):
        raw += b"\n"
    if b"\r\n" in document.original:
        raw = raw.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    return raw


def prepare_patch(plan: Plan, xsd: str | Path | None = None) -> tuple[Dataset, set[Path], dict]:
    """Build and validate the exact output without modifying either input."""
    if not plan.valid:
        raise PatcherError("Preflight blocked: resolve all errors, conflicts and unsupported items")
    if not plan.operations:
        raise PatcherError("No ADD changes to apply")
    if is_within(plan.master.folder, plan.source.folder) or is_within(
        plan.source.folder, plan.master.folder
    ):
        raise PatcherError("Master and Source must be separate folders with no nesting")
    plan.master.assert_unchanged()
    plan.source.assert_unchanged()
    # Build fresh trees from the captured bytes; scan input objects remain untouched.
    patched = Dataset(plan.master.folder)
    for file, doc in plan.master.documents.items():
        patched._parse(file, doc.original)
    for file, raw in plan.new_documents.items():
        patched._parse(file, raw)
    patched.reindex()
    changed = set()
    inserted: list[tuple[ET._Element, ET._Element]] = []
    created: list[tuple[ET._Element, ET._Element]] = []
    from .architecture import operation_parent

    operations = plan.operations
    for op in operations:
        parent = operation_parent(patched, op)
        container, was_created = _container(parent, op.container)
        if was_created:
            created.append((parent, container))
        node = copy.deepcopy(op.source)
        _append(container, node)
        if semantic(node) != semantic(op.source):
            raise PatcherError(f"Copied definition changed: {op.record.ObjectPath}")
        inserted.append((container, node))
        changed.add(op.target_file or Path(op.record.TargetFile))
        patched.reindex()
    patched.reindex()
    if patched.errors:
        raise PatcherError("Post-patch indexing failed: " + "; ".join(patched.errors))
    if len(operations) != len(inserted):
        raise PatcherError("Inserted definition count does not match planned additions")
    for op, (_, node) in zip(operations, inserted):
        # Packages contain staged children and have no independent reference contract.
        _, error, _ = (
            check_dependencies(node, patched.objects, plan.source)
            if op.record.Category not in {"Package", "Connector"}
            else ([], None, False)
        )
        if error:
            raise PatcherError(f"Post-patch reference validation failed: {error}")
        if op.record.Category == "Connector":
            from .architecture import check_connector

            error = check_connector(node, op.parent_path, patched.objects)
            if error:
                raise PatcherError(error)
        if op.record.Category == "RunnableAccess":
            error = check_access(
                node, op.parent_path, ACCESS_CONTAINERS[op.container], patched.objects
            )
            if error:
                raise PatcherError(error)
        error = check_order(operation_parent(patched, op))
        if error:
            raise PatcherError(error)
    repeat = compare(patched, plan.source)
    if not repeat.valid or repeat.summary["ADD"]:
        raise PatcherError("Post-patch idempotency/duplicate check failed")
    # Prove all original XML content is unchanged when the permitted additions are removed.
    proof = Dataset(plan.master.folder)
    proof.documents = {
        file: Document(file, doc.original, copy.deepcopy(doc.tree))
        for file, doc in patched.documents.items()
    }
    proof_nodes: dict[ET._Element, ET._Element] = {}
    for file, doc in patched.documents.items():
        proof_nodes.update(zip(doc.tree.iter(), proof.documents[file].tree.iter()))
    for _, node in reversed(inserted):
        copied = proof_nodes[node]
        if copied.getparent() is not None:
            copied.getparent().remove(copied)
    for _, container in reversed(created):
        copied = proof_nodes[container]
        if copied.getparent() is not None:
            copied.getparent().remove(copied)
    for file, doc in plan.master.documents.items():
        if semantic(proof.documents[file].tree.getroot()) != semantic(doc.tree.getroot()):
            raise PatcherError(f"Unrelated XML content changed in {file}")
    # Serialize and parse once more before changing any Master file.
    serialized = Dataset(plan.master.folder)
    for file, doc in patched.documents.items():
        serialized._parse(file, _serialize(doc) if file in changed else doc.original)
    serialized.reindex()
    if serialized.errors:
        raise PatcherError("Output XML validation failed: " + "; ".join(serialized.errors))
    for file, doc in serialized.documents.items():
        if semantic(doc.tree.getroot()) != semantic(patched.documents[file].tree.getroot()):
            raise PatcherError(f"XML serialization changed meaning in {file}")
    if xsd:
        validate_xsd(serialized, xsd)
    report = plan.report("validated", xsd=bool(xsd))
    report["changed_files"] = sorted(p.as_posix() for p in changed)
    report["post_patch_validation"] = {
        "references": True,
        "structure": True,
        "unrelated_content_preserved": True,
        "second_scan_add": repeat.summary["ADD"],
    }
    return serialized, changed, report


def apply_patch(plan: Plan, xsd: str | Path | None = None) -> PatchResult:
    serialized, changed, report = prepare_patch(plan, xsd)
    return commit_changes(plan, serialized, changed, report)
