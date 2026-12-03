"""Native saved-data-set pool reconciliation, metrics and source evidence."""

from __future__ import annotations

import json
import queue
import threading
import tkinter as tk
from collections.abc import Callable
from functools import partial
from pathlib import Path
from tkinter import filedialog, ttk
from typing import Any, cast

from loan_tape.pool_review import ReviewLine, review_lines, row_location
from loan_tape.pool_saved_sources import PoolDataSet, saved_headers
from loan_tape.pool_snapshot import (
    POOL_FIELDS,
    POSITION_FIELDS,
    PoolSnapshot,
    PoolSource,
    build_pool_snapshot,
)
from loan_tape.ranges import column_label
from loan_tape.rate_parser import RATE_UNITS, RateUnit
from loan_tape.selection import SavedTable
from loan_tape.source_adapters import load_scopes
from loan_tape.workbook_index import _digest
from loan_tape.workers import WorkerGroup
from loan_tape.xml_selection import SavedXmlTable

PAGE = 50


class PoolReviewWindow:
    def __init__(
        self,
        owner: tk.Misc,
        path: Path,
        workers: WorkerGroup,
        *,
        table: SavedTable | SavedXmlTable | None = None,
        current: Callable[[], SavedTable | SavedXmlTable] | None = None,
        jump: Callable[[SavedTable | SavedXmlTable, int, int], None] | None = None,
    ) -> None:
        self.path, self.workers, self.current, self.jump = path, workers, current, jump
        self.window = tk.Toplevel(owner)
        self.window.title(f"Pool analysis | {path.name}")
        self.window.geometry("990x720")
        self.window.minsize(740, 585)
        self.window.transient(owner.winfo_toplevel())
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        self.results: queue.Queue[tuple[Callable[[Any], None], Any]] = queue.Queue()
        self.cancelled = threading.Event()
        self.busy = self.closed = False
        self.scopes: list[PoolDataSet] = []
        self.table: PoolDataSet | None = None
        self.controls: tuple[Path, ...] = ()
        self.headers: list[str] = []
        self.fields: dict[str, ttk.Combobox] = {}
        self.literals: dict[tuple[str, str], str] = {}
        self.snapshot: PoolSnapshot | None = None
        self.document: dict[str, Any] = {}
        self.rows: dict[tuple[int, int], dict[str, Any]] = {}
        self.notes: dict[tuple[int, int], list[str]] = {}
        self.lines: dict[str, ReviewLine] = {}
        self.active_line: ReviewLine | None = None
        self.offset = 0
        self.servicer = tk.StringVar(self.window)
        self.portfolio = tk.StringVar(self.window)
        self.block = tk.StringVar(self.window)
        self.currencies = tk.StringVar(self.window, "USD")
        self.unit = tk.StringVar(self.window, "Undeclared")
        self.control_label = tk.StringVar(self.window, "No control selected")
        self.status = tk.StringVar(self.window)
        self.page = tk.StringVar(self.window)
        self._build()
        self.traces = [
            (var, var.trace_add("write", self._invalidate))
            for var in (self.servicer, self.portfolio, self.block, self.currencies, self.unit)
        ]
        self.poll_id = self.window.after(50, self._poll)
        if table is None:
            self._work(
                lambda: list(load_scopes(_digest(path, self.cancelled))), self._loaded_scopes
            )
        else:
            self._loaded_scopes([table])

    def _build(self) -> None:
        frame = ttk.Frame(self.window, padding=12)
        frame.pack(fill="both", expand=True)
        self.tabs = ttk.Notebook(frame)
        self.tabs.pack(fill="both", expand=True)
        setup = ttk.Frame(self.tabs, padding=12)
        conventions = ttk.Frame(self.tabs, padding=12)
        self.review_tab = ttk.Frame(self.tabs, padding=8)
        self.detail_tab = ttk.Frame(self.tabs, padding=8)
        for tab, label in (
            (setup, "Data set and fields"),
            (conventions, "Source codes"),
            (self.review_tab, "Pool results"),
            (self.detail_tab, "Source evidence"),
        ):
            self.tabs.add(tab, text=label)
        self._build_codes(conventions)
        setup.columnconfigure((1, 3), weight=1)
        ttk.Label(setup, text="Saved data set").grid(row=0, column=0, sticky="w")
        self.scope_box = ttk.Combobox(setup, state="readonly")
        self.scope_box.grid(row=0, column=1, columnspan=3, sticky="ew", pady=4)
        self.scope_box.bind("<<ComboboxSelected>>", self._choose_scope)
        for index, (label, var) in enumerate(
            (
                ("Servicer", self.servicer),
                ("Portfolio", self.portfolio),
                ("Source block", self.block),
                ("Currencies", self.currencies),
                ("Bare coupon unit", self.unit),
            )
        ):
            y, x = 1 + index // 2, 2 * (index % 2)
            ttk.Label(setup, text=label).grid(row=y, column=x, sticky="w", padx=(0, 6))
            widget = (
                ttk.Combobox(
                    setup, textvariable=var, state="readonly", values=("Undeclared", *RATE_UNITS)
                )
                if var is self.unit
                else ttk.Entry(setup, textvariable=var)
            )
            widget.grid(row=y, column=x + 1, sticky="ew", padx=(0, 12), pady=4)
        actions = ttk.Frame(setup)
        actions.grid(row=4, columnspan=4, sticky="ew", pady=8)
        ttk.Button(actions, text="Choose control CSVs...", command=self.choose_controls).pack(
            side="left"
        )
        ttk.Button(actions, text="Clear", command=lambda: self.set_controls(())).pack(
            side="left", padx=4
        )
        ttk.Label(actions, textvariable=self.control_label, wraplength=480).pack(
            side="left", padx=6
        )
        ttk.Separator(setup).grid(row=5, columnspan=4, sticky="ew", pady=4)
        for index, (field, label) in enumerate(POOL_FIELDS.items()):
            y, x = 6 + index // 2, 2 * (index % 2)
            ttk.Label(setup, text=label).grid(row=y, column=x, sticky="w", padx=(0, 6))
            box = ttk.Combobox(setup, state="readonly", width=20)
            box.grid(row=y, column=x + 1, sticky="ew", padx=(0, 12), pady=3)
            box.bind("<<ComboboxSelected>>", self._invalidate)
            self.fields[field] = box
        self.run_button = ttk.Button(setup, text="Run pool analysis", command=self.run)
        self.run_button.grid(row=12, columnspan=4, sticky="w", pady=12)
        self.summary = ttk.Treeview(
            self.review_tab,
            columns=("count", "principal", "result"),
            height=11,
            selectmode="browse",
        )
        self.summary.heading("#0", text="Scope or measure")
        self.summary.column("#0", width=330, minwidth=200)
        for col, title, width in (
            ("count", "Loans", 55),
            ("principal", "Principal", 120),
            ("result", "Result or reason", 220),
        ):
            self.summary.heading(col, text=title)
            self.summary.column(col, width=width, minwidth=50, stretch=col == "result")
        self.review_tab.columnconfigure(0, weight=1)
        self.review_tab.rowconfigure(0, weight=2)
        self.review_tab.rowconfigure(2, weight=1)
        self.summary.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(self.review_tab, command=self.summary.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.summary.configure(yscrollcommand=scroll.set)
        self.summary.bind("<<TreeviewSelect>>", self._select_line)
        bar = ttk.Frame(self.review_tab)
        bar.grid(row=1, columnspan=2, sticky="ew", pady=5)
        ttk.Label(bar, textvariable=self.page).pack(side="left")
        for label, delta in (("Previous", -1), ("Next", 1)):
            ttk.Button(bar, text=label, command=partial(self.page_records, delta)).pack(
                side="right"
            )
        self.records = ttk.Treeview(
            self.review_tab,
            columns=("location", "loan", "amount", "reason"),
            show="headings",
            height=5,
            selectmode="browse",
        )
        for col, label, width in (
            ("location", "Source record", 260),
            ("loan", "Loan ID", 85),
            ("amount", "Principal", 90),
            ("reason", "Reasons", 230),
        ):
            self.records.heading(col, text=label)
            self.records.column(col, width=width, minwidth=60)
        self.records.grid(row=2, column=0, sticky="nsew")
        rec_scroll = ttk.Scrollbar(self.review_tab, command=self.records.yview)
        rec_scroll.grid(row=2, column=1, sticky="ns")
        self.records.configure(yscrollcommand=rec_scroll.set)
        self.records.bind("<Double-1>", self.show_record)
        self.records.bind("<Return>", self.show_record)
        footer = ttk.Frame(self.review_tab)
        footer.grid(row=3, columnspan=2, sticky="ew", pady=4)
        ttk.Button(footer, text="Inspect source record", command=self.show_record).pack(side="left")
        self.save_button = ttk.Button(
            footer, text="Save snapshot JSON...", command=self.choose_output
        )
        self.save_button.pack(side="right")
        self.detail = tk.Text(self.detail_tab, wrap="word", state="disabled")
        detail_scroll = ttk.Scrollbar(self.detail_tab, command=self.detail.yview)
        self.detail.configure(yscrollcommand=detail_scroll.set)
        if self.jump:
            ttk.Button(self.detail_tab, text="Show in file preview", command=self.jump_record).pack(
                side="bottom", anchor="w"
            )
        detail_scroll.pack(side="right", fill="y")
        self.detail.pack(fill="both", expand=True)
        ttk.Label(frame, textvariable=self.status, wraplength=850).pack(anchor="w", pady=(6, 0))
        self._invalidate()

    def _build_codes(self, parent: ttk.Frame) -> None:
        self.code_fields = {
            **{
                f"{POOL_FIELDS[field]} missing marker": field
                for field in (
                    *POSITION_FIELDS,
                    "servicing_status",
                    "days_past_due",
                    "cash_coupon_rate",
                    "current_maturity_date",
                )
            },
            "Accepted servicing status": "status_codes",
        }
        bar = ttk.Frame(parent)
        bar.pack(fill="x", pady=(0, 8))
        self.code_type = ttk.Combobox(
            bar, state="readonly", values=tuple(self.code_fields), width=34
        )
        self.code_type.current(0)
        self.code_type.pack(side="left", padx=(0, 8))
        ttk.Label(bar, text="Exact source text").pack(side="left")
        self.code_text = ttk.Entry(bar, width=18)
        self.code_text.pack(side="left", padx=6)
        ttk.Button(bar, text="Add", command=self._add_code).pack(side="left")
        self.code_list = ttk.Treeview(
            parent, columns=("meaning", "literal"), show="headings", selectmode="browse", height=8
        )
        self.code_list.heading("meaning", text="Field and meaning")
        self.code_list.heading("literal", text="Source text")
        self.code_list.pack(fill="both", expand=True)
        ttk.Button(parent, text="Remove selected code", command=self._remove_code).pack(
            anchor="w", pady=6
        )

    def _add_code(self) -> None:
        label = self.code_type.get()
        raw = self.code_text.get()
        key = (self.code_fields[label], raw)
        if self.busy or not raw.strip() or key in self.literals:
            return
        self.literals[key] = self.code_list.insert("", "end", values=(label, raw))
        self.code_text.delete(0, "end")
        self._invalidate()

    def _remove_code(self) -> None:
        selected = self.code_list.selection()
        if not self.busy and selected:
            key = next(k for k, item in self.literals.items() if item == selected[0])
            self.code_list.delete(self.literals.pop(key))
            self._invalidate()

    def _invalidate(self, *_: object) -> None:
        self.snapshot = None
        self.document = {}
        self.rows.clear()
        self.notes.clear()
        self.lines.clear()
        self.active_line = None
        self.summary.delete(*self.summary.get_children())
        self.records.delete(*self.records.get_children())
        self._detail("")
        for tab in (self.review_tab, self.detail_tab):
            self.tabs.tab(tab, state="disabled")  # type: ignore[no-untyped-call]
        self.run_button.configure(state="normal" if self.table and not self.busy else "disabled")
        self.status.set("")

    def _work(self, action: Callable[[], Any], done: Callable[[Any], None]) -> None:
        if self.busy or self.closed:
            return
        self.busy = True
        self.cancelled = threading.Event()
        self.run_button.configure(state="disabled")
        self.scope_box.configure(state="disabled")
        self.status.set("Reading saved data...")

        def work() -> None:
            try:
                result = action()
            except Exception as error:
                result = error
            self.results.put((done, result))

        self.workers.start(work, "pool-review", self.cancelled)

    def _poll(self) -> None:
        if self.closed:
            return
        try:
            done, result = self.results.get_nowait()
        except queue.Empty:
            pass
        else:
            self.busy = False
            self.scope_box.configure(state="readonly")
            self.run_button.configure(state="normal" if self.table else "disabled")
            if isinstance(result, Exception):
                self.status.set(str(result))
            else:
                try:
                    done(result)
                except (ValueError, OSError, RuntimeError) as error:
                    self.status.set(str(error))
        self.poll_id = self.window.after(50, self._poll)

    def _loaded_scopes(self, scopes: list[PoolDataSet]) -> None:
        self.scopes = scopes
        self.scope_box.configure(values=[f"{s.name} ({s.id[:8]})" for s in scopes])
        if scopes:
            self.scope_box.current(0)
            self._choose_scope()
        else:
            self.status.set(
                "Save a complete CSV data set in CSV / XML text review, then reopen Pool analysis."
            )

    def _choose_scope(self, *_: object) -> None:
        index = self.scope_box.current()
        if self.busy or index < 0:
            return
        self.table = None
        self._invalidate()
        selected = self.scopes[index]

        def done(headers: list[str]) -> None:
            self.table = selected
            self.headers = headers
            choices = [
                "Unmapped",
                *(f"{i}. {name or '(no header)'}" for i, name in enumerate(headers, 1)),
            ]
            for field, box in self.fields.items():
                label = POOL_FIELDS[field]
                if isinstance(selected, SavedXmlTable):
                    label = label.replace(" ", "")
                box.configure(values=choices)
                box.current(headers.index(label) + 1 if headers.count(label) == 1 else 0)
            self.run_button.configure(state="normal")
            self.status.set("Confirm the whole-loan fields and source control scope.")

        self._work(lambda: saved_headers(self.path, selected, self.cancelled), done)

    def choose_controls(self) -> None:
        if self.busy:
            return
        paths = filedialog.askopenfilenames(
            parent=self.window,
            title="Independent source controls",
            filetypes=[("Control CSV", "*.csv")],
        )
        if paths:
            self.set_controls(tuple(Path(p) for p in paths))

    def set_controls(self, paths: tuple[Path, ...]) -> None:
        if self.busy:
            return
        self.controls = paths
        self.control_label.set(", ".join(p.name for p in paths) or "No control selected")
        self._invalidate()

    def run(self, output: Path | None = None) -> None:
        if self.busy or not self.table:
            return
        expected = self.snapshot.id if self.snapshot and output else None
        if output and not expected:
            return
        try:
            if self.current and self.current() != self.table:
                raise ValueError("The active data set changed. Reopen Pool analysis.")
            columns = {k: box.current() for k, box in self.fields.items() if box.current() > 0}
            source = PoolSource(
                self.path,
                self.servicer.get(),
                self.portfolio.get(),
                self.block.get(),
                self.table,
                columns,
            )
            currencies = tuple(self.currencies.get().replace(",", " ").split())
            coupon_unit = cast(RateUnit, self.unit.get()) if self.unit.get() in RATE_UNITS else None
        except (OSError, ValueError) as error:
            self.status.set(str(error))
            return
        if not output:
            self._invalidate()
        controls = self.controls
        markers: dict[str, list[str]] = {}
        for field, literal in self.literals:
            markers.setdefault(field, []).append(literal)
        statuses = markers.pop("status_codes", None)

        def done(snapshot: PoolSnapshot) -> None:
            if self.current and self.current() != source.data_set:
                raise ValueError("The active data set changed. Reopen Pool analysis.")
            if self._configuration() != config:
                self.status.set("Settings changed. Run the analysis again.")
                return
            self._show(snapshot)
            if output:
                self.status.set(f"Saved {output}")

        config = self._configuration()
        self._work(
            lambda: build_pool_snapshot(
                [source],
                currencies=currencies,
                coupon_unit=coupon_unit,
                missing_tokens=markers,
                status_codes=statuses,
                control_files=controls,
                stratify=True,
                weighted_averages=True,
                expected_snapshot_id=expected,
                output=output,
                cancelled=self.cancelled,
            ),
            done,
        )

    def _configuration(self) -> tuple[Any, ...]:
        return (
            self.table,
            self.servicer.get(),
            self.portfolio.get(),
            self.block.get(),
            self.currencies.get(),
            self.unit.get(),
            self.controls,
            tuple(self.literals),
            tuple(box.current() for box in self.fields.values()),
        )

    def _show(self, snapshot: PoolSnapshot) -> None:
        self._invalidate()
        self.snapshot = snapshot
        self.document = snapshot.to_dict()
        self.rows = {(r["source"], r["record"]): r for r in self.document["rows"]}
        for scope in self.document["weighted_averages"]["groups"]:
            for name in ("wac", "wam"):
                for r in scope[name]["records"]:
                    if r["reasons"]:
                        self.notes.setdefault((r["source"], r["record"]), []).append(
                            f"{name.upper()}: " + ", ".join(r["reasons"])
                        )
        for scope in self.document["stratifications"]["groups"]:
            for field in ("servicing_status", "days_past_due"):
                for bucket in scope[field]["buckets"]:
                    for r in bucket["records"]:
                        if r.get("reason"):
                            self.notes.setdefault((r["source"], r["record"]), []).append(
                                f"{POOL_FIELDS[field]}: {r['reason']}"
                            )
        for label, lines in review_lines(self.document):
            parent = self.summary.insert("", "end", text=label, open=True)
            for line in lines:
                item = self.summary.insert(
                    parent,
                    "end",
                    text=line.label,
                    values=tuple(
                        "" if value is None else value
                        for value in (line.count, line.principal, line.result)
                    ),
                )
                self.lines[item] = line
        self.tabs.tab(self.review_tab, state="normal")  # type: ignore[no-untyped-call]
        self.tabs.select(self.review_tab)  # type: ignore[no-untyped-call]
        self.page.set("Select a balance, bucket or measure to see its loan records.")
        report = self.document["reconciliation"]
        self.status.set(
            f"{self.document['sources'][0]['data_set']['name']} | Reconciliation {report['status']} | {len(self.rows)} source records"
        )

    def _select_line(self, *_: object) -> None:
        selected = self.summary.selection()
        self.active_line = self.lines.get(selected[0]) if selected else None
        self.offset = 0
        self.page_records(0)

    def page_records(self, delta: int) -> None:
        self.records.delete(*self.records.get_children())
        refs = self.active_line.records if self.active_line else ()
        self.offset = max(
            0, min(self.offset + delta * PAGE, (max(1, len(refs)) - 1) // PAGE * PAGE)
        )
        for key in refs[self.offset : self.offset + PAGE]:
            row = self.rows[key]
            self.records.insert(
                "",
                "end",
                iid=f"{key[0]}:{key[1]}",
                values=(
                    row_location(row, self.document["sources"][key[0] - 1]),
                    row["loan_id"] or "",
                    row["outstanding_principal"] or "",
                    ", ".join([*row["reasons"], *self.notes.get(key, [])]),
                ),
            )
        self.page.set(
            f"Records {self.offset + 1} to {min(len(refs), self.offset + PAGE)} of {len(refs)}"
            if refs
            else "No loan records for this line."
        )
        self.tabs.tab(self.detail_tab, state="disabled")  # type: ignore[no-untyped-call]
        self._detail("")

    def _selected(self) -> tuple[int, int] | None:
        selected = self.records.selection()
        if not selected:
            return None
        source, row = selected[0].split(":")
        return int(source), int(row)

    def _detail(self, value: str) -> None:
        self.detail.configure(state="normal")
        self.detail.delete("1.0", "end")
        self.detail.insert("1.0", value)
        self.detail.configure(state="disabled")

    def show_record(self, *_: object) -> None:
        key = self._selected()
        if not key:
            return
        row = self.rows[key]
        source = self.document["sources"][key[0] - 1]
        lines = [
            row_location(row, source),
            f"Source SHA-256: {source['source_sha256']}",
            f"Disposition: {row['disposition']}",
            *row["reasons"],
            *self.notes.get(key, []),
            "",
        ]
        for i, label in enumerate(source["headers"]):
            value = (
                json.dumps(row["raw"][i], ensure_ascii=False) if i < len(row["raw"]) else "(absent)"
            )
            reference = (
                f"{column_label(source['source_options']['first_column'] + i)}{key[1]}"
                if source["format"] == "excel"
                else str(i + 1)
            )
            lines.append(f"{reference}. {label} = {value}")
            if "cells" in row:
                lines.append("    " + json.dumps(row["cells"][i], ensure_ascii=False))
        self._detail("\n".join(lines))
        self.tabs.tab(self.detail_tab, state="normal")  # type: ignore[no-untyped-call]
        self.tabs.select(self.detail_tab)  # type: ignore[no-untyped-call]

    def jump_record(self) -> None:
        key = self._selected()
        if not key or not self.jump or not isinstance(self.table, (SavedTable, SavedXmlTable)):
            return
        field = self.active_line.field if self.active_line else "outstanding_principal"
        source = self.document["sources"][key[0] - 1]
        column = source["field_columns"].get(
            field, source["field_columns"]["outstanding_principal"]
        )
        try:
            self.jump(
                self.table, source["source_options"].get("first_column", 1) + column - 1, key[1]
            )
        except (ValueError, OSError) as error:
            self.status.set(str(error))

    def choose_output(self) -> None:
        if not self.busy and self.snapshot:
            name = filedialog.asksaveasfilename(
                parent=self.window,
                title="Save a new pool snapshot",
                defaultextension=".json",
                filetypes=[("Pool snapshot", "*.json")],
            )
            if name:
                self.run(Path(name))

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self.cancelled.set()
        self.window.after_cancel(self.poll_id)
        for var, trace in self.traces:
            var.trace_remove("write", trace)
        self.window.destroy()
