"""Open each saved synthetic data set and trace the reconciled pool to native records."""

import hashlib
import os
import sys
import tempfile
import time
from collections.abc import Callable
from contextlib import chdir
from pathlib import Path
from tkinter import Tk
from typing import Any

from loan_tape.intake import IntakeStore
from loan_tape.pool_saved_sources import PoolDataSet, saved_headers
from loan_tape.pool_snapshot import POOL_FIELDS, PoolSource, build_pool_snapshot
from loan_tape.ranges import parse_range
from loan_tape.selection import SavedTable, SourceSelection, TableSelections, save_tables
from loan_tape.source_adapters import create_csv_scope
from loan_tape.ui import LoanTapeApp, create_root
from loan_tape.xml_preview import read_xml_preview
from loan_tape.xml_selection import SavedXmlTable, XmlDataSet, XmlSelections, save_xml_selections


def save_sample_scope(path: Path) -> PoolDataSet:
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if path.suffix == ".csv":
        return create_csv_scope(path, "Whole loans", "utf-8-sig", ",", True)
    if path.suffix == ".xlsx":
        table = SavedTable(
            "1" * 32, "Whole loans", SourceSelection(digest, "Whole loans", parse_range("C3:M6"), 3)
        )
        save_tables(TableSelections(digest, (table,), table.id))
        return table
    preview = read_xml_preview(path, group_path=("Tape", "Loan"))
    item = XmlDataSet("2" * 32, "Whole loans", ("Tape", "Loan"))
    save_xml_selections(XmlSelections(digest, (item,), item.id))
    assert preview.selected_record_group and preview.record_count and preview.field_count
    return SavedXmlTable(
        item.id,
        item.name,
        digest,
        item.group_path,
        preview.selected_record_group,
        preview.record_count,
        preview.field_count,
    )


def verify(document: dict[str, Any]) -> None:
    (group,) = document["reconciliation"]["groups"]
    assert (
        group["status"],
        group["reported_count"],
        group["reported_principal"],
        group["principal_residual"],
    ) == ("reconciled", 3, "110.00", "0.00")
    assert group["dispositions"]["included"]["known_principal"] == "100.00"
    assert group["dispositions"]["excluded"]["known_principal"] == "10.00"
    (metrics,) = document["weighted_averages"]["groups"]
    assert (metrics["wac"]["value"], metrics["wam"]["value"]) == ("6.20", "220.00")
    assert metrics["wac"]["used_principal"] == metrics["wam"]["used_principal"] == "100.00"
    (tables,) = document["stratifications"]["groups"]
    assert [
        (b["label"], b["outstanding_principal"])
        for b in tables["days_past_due"]["buckets"]
        if b["loan_count"]
    ] == [("0", "60.00"), ("30-59", "40.00")]


def pump(root: Tk, ready: Callable[[], bool], *, timeout: float = 25) -> None:
    deadline = time.monotonic() + timeout
    while not ready():
        root.update()
        if time.monotonic() > deadline:
            raise RuntimeError("Pool desktop action timed out.")
        time.sleep(0.01)
    root.update()


def desktop(app: LoanTapeApp, path: Path, control: Path) -> None:
    # The optional Excel reader allows 45 seconds plus owned-process cleanup.
    preview_timeout = 70 if path.suffix == ".xlsx" else 25
    app.add_file(path)
    pump(app.root, lambda: app.worker is None)
    app.inspect_button.invoke()
    panel = app.inspector
    assert panel is not None
    pump(app.root, lambda: not panel.busy, timeout=preview_timeout)
    assert panel.pool_button is not None
    panel.pool_button.invoke()
    window = panel.pool_review
    assert window is not None, panel.status.get()
    pump(app.root, lambda: not window.busy)
    assert window.table is not None, window.status.get()
    window.servicer.set("SYN-SERVICER")
    window.portfolio.set("SYN-BOOK")
    window.block.set("Whole loans")
    window.set_controls((control,))
    window.run_button.invoke()
    pump(app.root, lambda: not window.busy)
    assert window.snapshot, window.status.get()
    verify(window.document)
    for label, loan, expected in (("Excluded", "0003", "10.00"), ("30-59", "0002", "40.00")):
        (item,) = [item for item, line in window.lines.items() if line.label == label]
        window.summary.selection_set(item)
        app.root.update()
        (row,) = window.records.get_children()
        window.records.selection_set(row)
        window.show_record()
        record = window.detail.get("1.0", "end")
        assert loan in record and window.records.item(row, "values")[2] == expected
        position = int(row.split(":")[1])
        if path.suffix != ".csv":
            window.jump_record()
            pump(app.root, lambda: not panel.busy, timeout=preview_timeout)
            assert panel.table.selection() == (str(position),)
    output = Path.cwd() / f"pool-{path.suffix[1:]}.json"
    window.run(output)
    pump(app.root, lambda: not window.busy)
    assert output.read_bytes() == window.snapshot.document_json.encode("ascii")
    if path.suffix == ".csv":
        different = Path.cwd() / "different-control.csv"
        different.write_bytes(control.read_bytes().replace(b"110.00", b"111.00"))
        window.set_controls((different,))
        window.code_type.set("Accepted servicing status")
        window.code_text.insert(0, "CURRENT")
        window._add_code()
        window.run_button.invoke()
        pump(app.root, lambda: not window.busy)
        assert window.document["reconciliation"]["status"] == "provisional"
        assert window.document["reconciliation"]["groups"][0]["principal_residual"] == "1.00"
        table = window.document["stratifications"]["groups"][0]["servicing_status"]
        assert (
            next(b for b in table["buckets"] if b["kind"] == "unclassified")[
                "outstanding_principal"
            ]
            == "40.00"
        )
    window.close()
    panel.close()


def main() -> None:
    fixtures = Path(sys.argv[1]).resolve()
    with (
        tempfile.TemporaryDirectory(prefix="pool-smoke-", dir=Path.cwd()) as directory,
        chdir(directory),
    ):
        gui = os.name == "nt" or bool(os.environ.get("DISPLAY"))
        root = create_root() if gui else None
        app = LoanTapeApp(root, IntakeStore(Path(directory) / "inputs")) if root else None
        if root:
            root.withdraw()
        try:
            for suffix, control in (
                ("csv", fixtures / "source_control.csv"),
                ("xlsx", fixtures / "weighted/excel_control.csv"),
                ("xml", fixtures / "weighted/xml_control.csv"),
            ):
                source = fixtures / "weighted" / f"whole_loans.{suffix}"
                before = source.read_bytes()
                table = save_sample_scope(source)
                if app:
                    print(f"Checking desktop pool review for {source.name}", flush=True)
                    desktop(app, source, control)
                else:
                    labels = saved_headers(source, table, None)
                    columns = {
                        k: labels.index(v.replace(" ", "") if suffix == "xml" else v) + 1
                        for k, v in POOL_FIELDS.items()
                    }
                    delivery = PoolSource(
                        source, "SYN-SERVICER", "SYN-BOOK", "Whole loans", table, columns
                    )
                    verify(
                        build_pool_snapshot(
                            [delivery],
                            control_files=[control],
                            stratify=True,
                            weighted_averages=True,
                        ).to_dict()
                    )
                assert source.read_bytes() == before
        finally:
            if app and root:
                if app.inspector:
                    app.inspector.close()
                app.workers.cancel_reads()
                pump(root, lambda: not app.workers.active_names())
                root.destroy()
    print(
        "Saved CSV, Excel and XML passed pool acceptance"
        + (" and native desktop drill-down." if gui else " (headless).")
    )


if __name__ == "__main__":
    main()
