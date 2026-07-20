"""Resumable CSV writer with checkpoint persistence.

Used by paginated extractor tools (sheets_inventory, fields_inventory) so
they can survive mid-run interruptions — auth timeout, network glitch, the
user hitting Ctrl+C — without losing the work already done. Rows get
appended to `<final>.partial` every flush, and a JSON checkpoint records
the latest pagination cursor. Re-running the tool with the same target
paths resumes from the saved cursor and continues appending.

Usage:

    cp = CheckpointedCsvWriter(
        final_path="output/tableau_fields_<utc>.csv",
        cursor_path="output/.tableau_fields_oldSite.checkpoint.json",
        columns=["site_name", "field_id", ...],
    )
    cursor = cp.cursor  # None on a fresh run, restored on resume
    for page in paginate_adaptive(..., start_cursor=cursor):
        rows = [build_row(...) for n in page.nodes]
        cp.append(rows)
        cp.save_cursor(page.end_cursor)
    cp.commit()  # rename .partial -> final, delete checkpoint
"""
from __future__ import annotations

import csv
import json
import os
import sys
from pathlib import Path


class CheckpointedCsvWriter:
    def __init__(
        self,
        final_path: str | Path,
        cursor_path: str | Path,
        columns: list[str],
    ):
        self.final_path = Path(final_path)
        self.cursor_path = Path(cursor_path)
        # Keep the .partial sitting next to where the final CSV will land so a
        # user inspecting the directory mid-run can spot in-flight work.
        self.partial_path = self.final_path.with_suffix(
            self.final_path.suffix + ".partial"
        )
        self.columns = list(columns)
        self.cursor: str | None = None
        self.rows_written = 0

        if self.cursor_path.exists():
            try:
                state = json.loads(self.cursor_path.read_text())
                self.cursor = state.get("cursor")
                self.rows_written = int(state.get("rows", 0))
                cursor_preview = (self.cursor or "")[:8] + (
                    "..." if self.cursor and len(self.cursor) > 8 else ""
                )
                print(
                    f"  resuming from checkpoint: cursor={cursor_preview!r}, rows so far={self.rows_written}",
                    file=sys.stderr,
                )
            except Exception as exc:
                print(
                    f"  warning: bad checkpoint at {self.cursor_path}: {exc}",
                    file=sys.stderr,
                )
                self.cursor = None
                self.rows_written = 0

        # Initialize the partial CSV with a header row if this is a fresh run.
        if not self.partial_path.exists():
            self.partial_path.parent.mkdir(parents=True, exist_ok=True)
            with self.partial_path.open("w", newline="", encoding="utf-8") as partial_file:
                csv.DictWriter(partial_file, fieldnames=self.columns).writeheader()

    def append(self, rows: list[dict]) -> None:
        """Append rows to the partial CSV and bump the running row count."""
        if not rows:
            return
        with self.partial_path.open("a", newline="", encoding="utf-8") as partial_file:
            writer = csv.DictWriter(partial_file, fieldnames=self.columns)
            writer.writerows(rows)
        self.rows_written += len(rows)

    def save_cursor(self, cursor: str | None) -> None:
        """Atomically persist the cursor + row count via tmp file + rename, so a
        crash mid-write never leaves a half-written checkpoint."""
        self.cursor = cursor
        tmp_path = self.cursor_path.with_suffix(self.cursor_path.suffix + ".tmp")
        tmp_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path.write_text(json.dumps({
            "cursor": cursor,
            "rows": self.rows_written,
            "csv_partial": str(self.partial_path),
        }))
        os.replace(tmp_path, self.cursor_path)

    def commit(self) -> Path:
        """Finalize: rename partial -> final, remove checkpoint."""
        os.replace(self.partial_path, self.final_path)
        if self.cursor_path.exists():
            self.cursor_path.unlink()
        return self.final_path

    def discard(self) -> None:
        """Drop both partial and checkpoint (e.g., on fatal error or explicit
        --no-resume restart)."""
        if self.partial_path.exists():
            self.partial_path.unlink()
        if self.cursor_path.exists():
            self.cursor_path.unlink()
