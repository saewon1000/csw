from __future__ import annotations

import csv
import base64
import contextlib
import hashlib
import html.parser
import io
import json
import math
import os
import re
import sqlite3
import sys
import tempfile
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse
import webbrowser


APP_DIR = Path(__file__).resolve().parent
STATIC_DIR = APP_DIR / "static"
HOST = "127.0.0.1"
PORT = 8765
MAX_BODY_BYTES = 32 * 1024 * 1024
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_LEGACY_FILE_BYTES = 5 * 1024 * 1024
MAX_LEGACY_TOTAL_BYTES = 20 * 1024 * 1024
MAX_LEGACY_FILES = 10
MAX_ITEMS = 500
MAX_AMOUNT = 10**12


def default_db_path() -> Path:
    root = os.environ.get("LOCALAPPDATA")
    if not root:
        root = str(Path.home() / "AppData" / "Local")
    return Path(os.environ.get("PAYSLIP_DB", str(Path(root) / "PayslipTracker" / "payslip.sqlite3")))


def connect_db(db_path: Path | None = None) -> sqlite3.Connection:
    path = db_path or default_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


@contextlib.contextmanager
def database(db_path: Path | None = None):
    connection = connect_db(db_path)
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def initialize_db(db_path: Path | None = None) -> None:
    with database(db_path) as connection:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS payroll_imports (
                id INTEGER PRIMARY KEY,
                period TEXT NOT NULL,
                kind TEXT NOT NULL CHECK (kind IN ('salary', 'bonus')),
                filename TEXT NOT NULL,
                content_hash TEXT NOT NULL UNIQUE,
                imported_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS payroll_items (
                id INTEGER PRIMARY KEY,
                import_id INTEGER NOT NULL REFERENCES payroll_imports(id) ON DELETE CASCADE,
                label TEXT NOT NULL,
                amount INTEGER NOT NULL CHECK (amount BETWEEN -1000000000000 AND 1000000000000)
            );
            CREATE TABLE IF NOT EXISTS compensation_history (
                id INTEGER PRIMARY KEY,
                effective_date TEXT NOT NULL,
                annual_salary INTEGER NOT NULL CHECK (annual_salary > 0),
                description TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_payroll_period ON payroll_imports(period);
            CREATE INDEX IF NOT EXISTS idx_compensation_date ON compensation_history(effective_date);
            """
        )


def _parse_amount(value: str) -> int | None:
    cleaned = value.strip().replace(",", "").replace(" ", "").replace("\u00a0", "")
    cleaned = cleaned.replace("₩", "").replace("원", "").replace("KRW", "").replace("−", "-")
    negative = cleaned.startswith("(") and cleaned.endswith(")")
    if negative:
        cleaned = cleaned[1:-1]
    if not re.fullmatch(r"[+-]?\d{1,15}", cleaned):
        return None
    amount = int(cleaned)
    if negative:
        amount = -amount
    if abs(amount) > MAX_AMOUNT:
        return None
    return amount


def _is_deduction_label(label: str) -> bool:
    terms = (
        "소득세",
        "국민연금",
        "건강보험",
        "건보료",
        "고용보험",
        "장기요양",
        "상조회비",
        "복지기금",
        "연금저축",
        "연말기부금",
        "공제",
    )
    return any(term in label for term in terms)


def _is_summary_label(label: str) -> bool:
    terms = ("총액", "합계", "총지급", "공제총", "실지급액", "실수령액", "차인지급액")
    return any(term in label for term in terms)


def _is_nonfinancial_label(label: str) -> bool:
    terms = ("감사", "노고", "통상일급", "대출잔액", "근로시간", "공제시간", "근로일수")
    return any(term in label for term in terms)


class TableReader(html.parser.HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.table_depth = 0
        self.row: list[str] | None = None
        self.cell: list[str] | None = None
        self.rows: list[list[str]] = []
        self.text: list[str] = []
        self.ignored_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("head", "title", "script", "style", "template"):
            self.ignored_depth += 1
        if tag == "table":
            self.table_depth += 1
        elif tag == "tr" and self.table_depth == 1:
            self.row = []
        elif tag in ("td", "th") and self.table_depth == 1 and self.row is not None:
            self.cell = []
        elif tag == "br" and self.cell is not None:
            self.cell.append(" ")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        if tag in ("head", "title", "script", "style", "template"):
            self.ignored_depth = max(0, self.ignored_depth - 1)
        if tag in ("td", "th") and self.table_depth == 1 and self.cell is not None:
            value = " ".join("".join(self.cell).split())
            if self.row is not None:
                self.row.append(value)
            self.cell = None
        elif tag == "tr" and self.table_depth == 1:
            if self.row:
                self.rows.append(self.row)
            self.row = None
        elif tag == "table":
            self.table_depth = max(0, self.table_depth - 1)

    def handle_data(self, data: str) -> None:
        if self.ignored_depth:
            return
        self.text.append(data)
        if self.cell is not None:
            self.cell.append(data)


def parse_statement_metadata(content: str) -> dict[str, str]:
    reader = TableReader()
    reader.feed(content)
    reader.close()
    text = "".join("".join(reader.text).split())
    headings = re.findall(r"(?<!\d)(\d{4})년(\d{1,2})월(급여|상여)명세서", text)
    if not headings:
        raise ValueError("본문 제목에서 급여월과 유형을 인식하지 못했습니다. 'YYYY년 MM월 급여/상여 명세서'를 확인하세요.")
    if any(not 1 <= int(month) <= 12 for _, month, _ in headings):
        raise ValueError("명세서 제목의 급여월이 올바르지 않습니다. 1~12월인지 확인하세요.")
    metadata = {
        ("%s-%02d" % (year, int(month)), "bonus" if kind == "상여" else "salary")
        for year, month, kind in headings
    }
    if len(metadata) != 1:
        raise ValueError("본문에 서로 다른 급여월 또는 유형이 있습니다. 명세서 한 개가 포함된 파일을 선택하세요.")
    period, kind = metadata.pop()
    return {"period": period, "kind": kind}


def parse_html(content: str) -> dict[str, list]:
    reader = TableReader()
    reader.feed(content)
    reader.close()
    items: list[dict[str, int | str]] = []
    unparsed_rows: list[list[str]] = []

    row_text = ["".join("".join(cell.split()) for cell in row) for row in reader.rows]
    has_salary_sections = any("지급명세" in text or "공제명세" in text for text in row_text)
    eligible = []
    in_salary_section = not has_salary_sections
    for text in row_text:
        if "지급명세" in text or "공제명세" in text:
            in_salary_section = True
            eligible.append(False)
        elif any(section in text for section in ("기본사항", "근태사항")):
            in_salary_section = False
            eligible.append(False)
        else:
            eligible.append(in_salary_section)

    matched_cells = [set() for _ in reader.rows]

    def add_item(row_index: int, cell_index: int, label: str, amount_text: str, value_row: int, value_index: int) -> bool:
        label = " ".join(label.split())
        amount = _parse_amount(amount_text)
        if not label or _parse_amount(label) is not None or amount is None:
            return False
        if _is_summary_label(label) or _is_nonfinancial_label(label):
            return False
        if amount > 0 and _is_deduction_label(label):
            amount = -amount
        items.append({"label": label[:120], "amount": amount})
        matched_cells[row_index].add(cell_index)
        matched_cells[value_row].add(value_index)
        if len(items) > MAX_ITEMS:
            raise ValueError("인식된 항목이 500개를 초과합니다. 파일을 나누어 가져오세요.")
        return True

    for row_index, row in enumerate(reader.rows):
        if not eligible[row_index]:
            continue
        matched: set[int] = set()
        for index in range(len(row) - 1):
            if add_item(row_index, index, row[index], row[index + 1], row_index, index + 1):
                matched.update((index, index + 1))
        if matched or row_index + 1 >= len(reader.rows) or not eligible[row_index + 1]:
            continue
        labels = [(index, cell.strip()) for index, cell in enumerate(row) if cell.strip()]
        amounts = [
            (index, cell.strip())
            for index, cell in enumerate(reader.rows[row_index + 1])
            if cell.strip()
        ]
        if (
            labels
            and len(labels) == len(amounts)
            and all(_parse_amount(label) is None for _, label in labels)
            and all(_parse_amount(amount) is not None for _, amount in amounts)
        ):
            for (label_index, label), (amount_index, amount) in zip(labels, amounts):
                add_item(row_index, label_index, label, amount, row_index + 1, amount_index)

    for row_index, row in enumerate(reader.rows):
        if not eligible[row_index]:
            continue
        remaining = [cell.strip() for index, cell in enumerate(row) if index not in matched_cells[row_index] and cell.strip()]
        if remaining and any(_parse_amount(cell) is not None for cell in remaining):
            if not any(_is_nonfinancial_label(cell) for cell in remaining) and any(
                _parse_amount(cell) is None for cell in remaining
            ):
                unparsed_rows.append([cell[:300] for cell in row[:12]])

    return {
        "items": items,
        "unparsed_rows": unparsed_rows[:200],
        "unparsed_count": len(unparsed_rows),
        "unparsed_truncated": len(unparsed_rows) > 200,
    }


def decode_html_upload(encoded: object) -> tuple[str, bytes]:
    if not isinstance(encoded, str):
        raise ValueError("HTML 파일 내용이 없습니다.")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (ValueError, base64.binascii.Error) as exc:
        raise ValueError("HTML 파일 인코딩이 올바르지 않습니다.") from exc
    if not raw or len(raw) > MAX_FILE_BYTES:
        raise ValueError("2MB 이하의 HTML 파일만 가져올 수 있습니다.")

    declaration = re.search(rb"charset\s*=\s*['\"]?\s*([A-Za-z0-9._-]+)", raw[:8192], re.IGNORECASE)
    encodings = []
    if raw.startswith(b"\xef\xbb\xbf"):
        encodings.append("utf-8-sig")
    if declaration:
        declared = declaration.group(1).decode("ascii").lower()
        encodings.extend(
            {
                "utf-8": ["utf-8-sig"],
                "utf8": ["utf-8-sig"],
                "euc-kr": ["euc-kr"],
                "ks_c_5601-1987": ["euc-kr"],
                "ks_c_5601-1989": ["euc-kr"],
                "cp949": ["cp949"],
                "x-windows-949": ["cp949"],
                "windows-949": ["cp949"],
                "windows-1252": ["cp1252"],
                "iso-8859-1": ["latin-1"],
            }.get(declared, [])
        )
    encodings.extend(["utf-8-sig", "cp949", "latin-1"])
    for encoding in dict.fromkeys(encodings):
        try:
            return raw.decode(encoding), raw
        except UnicodeDecodeError:
            continue
    raise ValueError("HTML 파일의 문자 인코딩을 확인할 수 없습니다.")


def _legacy_source_priority(filename: str) -> tuple:
    match = re.search(r"(\d{2,4})-(\d{2,4})", filename)
    if not match:
        return (0, 0, filename.casefold())
    start, end = (int(value) for value in match.groups())
    if start < 100:
        start += 2000
    if end < 100:
        end += 2000
    return (end, start, filename.casefold())


def parse_legacy_workbooks(files: object) -> dict:
    if not isinstance(files, list) or not files or len(files) > MAX_LEGACY_FILES:
        raise ValueError("가져올 엑셀 파일은 1~10개를 선택하세요.")
    try:
        import openpyxl
    except ImportError as exc:
        raise ValueError("기존 엑셀 이관에는 openpyxl이 필요합니다. requirements.txt를 설치하세요.") from exc

    total_size = 0
    monthly_candidates: dict[str, list[dict]] = {}
    compensation_candidates: dict[str, list[dict]] = {}
    duplicate_months = 0
    duplicate_salaries = 0
    item_rows = list(range(5, 16)) + list(range(17, 31))
    for uploaded in files:
        if not isinstance(uploaded, dict) or not isinstance(uploaded.get("name"), str):
            raise ValueError("엑셀 파일 정보가 올바르지 않습니다.")
        name = Path(uploaded["name"].replace("\\", "/")).name[:200] or "기존 급여 파일"
        encoded_file = uploaded.get("content_base64")
        if not isinstance(encoded_file, str):
            raise ValueError("엑셀 파일 내용이 올바르지 않습니다.")
        try:
            raw = base64.b64decode(encoded_file, validate=True)
        except (ValueError, base64.binascii.Error) as exc:
            raise ValueError("엑셀 파일 인코딩이 올바르지 않습니다.") from exc
        total_size += len(raw)
        if not raw or len(raw) > MAX_LEGACY_FILE_BYTES or total_size > MAX_LEGACY_TOTAL_BYTES:
            raise ValueError("엑셀 파일은 개별 5MB, 전체 20MB 이하여야 합니다.")

        value_book = None
        formula_book = None
        try:
            value_book = openpyxl.load_workbook(io.BytesIO(raw), read_only=False, data_only=True)
            formula_book = openpyxl.load_workbook(io.BytesIO(raw), read_only=False, data_only=False)
        except Exception as exc:
            if value_book is not None:
                value_book.close()
            if formula_book is not None:
                formula_book.close()
            raise ValueError("%s 파일을 읽을 수 없습니다. 매크로 엑셀(.xlsm)을 선택하세요." % name) from exc

        try:
            if "정리" not in value_book.sheetnames or "정리" not in formula_book.sheetnames:
                raise ValueError("%s 파일에 '정리' 시트가 없습니다." % name)
            ws = value_book["정리"]
            formula_ws = formula_book["정리"]
            source_digest = hashlib.sha256(raw).hexdigest()

            for start_year_cell, first_month_column in (("C3", 3), ("P3", 16)):
                year_value = ws[start_year_cell].value
                if isinstance(year_value, bool) or not isinstance(year_value, (int, float)):
                    raise ValueError("%s 파일의 %s 연도가 올바르지 않습니다." % (name, start_year_cell))
                year = int(year_value)
                if year != year_value or not 1900 <= year <= 2200:
                    raise ValueError("%s 파일의 %s 연도가 올바르지 않습니다." % (name, start_year_cell))

                for month_offset in range(12):
                    column = first_month_column + month_offset
                    period = "%04d-%02d" % (year, month_offset + 1)
                    items = []
                    for row in item_rows:
                        raw_amount = ws.cell(row, column).value
                        formula_value = formula_ws.cell(row, column).value
                        if raw_amount is None:
                            if isinstance(formula_value, str) and formula_value.startswith("="):
                                raise ValueError(
                                    "%s 파일 %s 셀의 계산 결과가 없습니다. 엑셀에서 다시 저장한 뒤 가져오세요."
                                    % (name, formula_ws.cell(row, column).coordinate)
                                )
                            continue
                        label_value = ws.cell(row, 2).value
                        if not isinstance(label_value, str) or not label_value.strip():
                            raise ValueError("%s 파일 %s 행의 항목명이 비어 있습니다." % (name, row))
                        if isinstance(raw_amount, bool):
                            raise ValueError("%s 파일의 급여 금액 형식이 올바르지 않습니다." % name)
                        if isinstance(raw_amount, (int, float)):
                            if not math.isfinite(raw_amount) or not float(raw_amount).is_integer():
                                raise ValueError("%s 파일의 급여 금액은 정수여야 합니다." % name)
                            amount = int(raw_amount)
                        else:
                            amount = _parse_amount(str(raw_amount))
                            if amount is None:
                                raise ValueError(
                                    "%s 파일 %s 셀의 급여 금액을 읽을 수 없습니다."
                                    % (name, formula_ws.cell(row, column).coordinate)
                                )
                        if abs(amount) > MAX_AMOUNT:
                            raise ValueError("%s 파일의 급여 금액이 허용 범위를 벗어났습니다." % name)
                        # The legacy sheet stores deductions as positive amounts; signed items make
                        # the imported monthly total equal earnings minus deductions.
                        if 17 <= row <= 30:
                            amount = -abs(amount)
                        items.append({"label": label_value.strip()[:120], "amount": amount})
                    if items:
                        record = {
                            "period": period,
                            "filename": name,
                            "source_digest": source_digest,
                            "items": items,
                            "total": sum(item["amount"] for item in items),
                        }
                        candidates = monthly_candidates.setdefault(period, [])
                        current_items = [(item["label"], item["amount"]) for item in items]
                        identical = any(
                            [(item["label"], item["amount"]) for item in candidate["items"]] == current_items
                            for candidate in candidates
                        )
                        if identical:
                            duplicate_months += 1
                        else:
                            candidates.append(record)

                raw_salary = ws.cell(33, first_month_column).value
                formula_salary = formula_ws.cell(33, first_month_column).value
                if raw_salary is not None:
                    if isinstance(raw_salary, bool):
                        raise ValueError("%s 파일의 연봉 셀 형식이 올바르지 않습니다." % name)
                    if isinstance(raw_salary, (int, float)):
                        if not math.isfinite(raw_salary) or not float(raw_salary).is_integer():
                            raise ValueError("%s 파일의 연봉은 정수여야 합니다." % name)
                        annual_salary = int(raw_salary)
                    else:
                        annual_salary = _parse_amount(str(raw_salary))
                        if annual_salary is None:
                            raise ValueError("%s 파일의 연봉을 읽을 수 없습니다." % name)
                    if not 0 < annual_salary <= MAX_AMOUNT:
                        raise ValueError("%s 파일의 연봉 금액이 올바르지 않습니다." % name)
                    effective_date = "%04d-01-01" % year
                    record = {
                        "effective_date": effective_date,
                        "annual_salary": annual_salary,
                        "description": "기존 엑셀 이관",
                    }
                    candidates = compensation_candidates.setdefault(effective_date, [])
                    identical = any(candidate["annual_salary"] == annual_salary for candidate in candidates)
                    if identical:
                        duplicate_salaries += 1
                    else:
                        candidates.append(dict(record, filename=name, source_digest=source_digest))
                elif isinstance(formula_salary, str) and formula_salary.startswith("="):
                    raise ValueError(
                        "%s 파일 %s 셀의 연봉 계산 결과가 없습니다. 엑셀에서 다시 저장한 뒤 가져오세요."
                        % (name, formula_ws.cell(33, first_month_column).coordinate)
                    )
        finally:
            value_book.close()
            formula_book.close()

    if not monthly_candidates and not compensation_candidates:
        raise ValueError("선택한 파일에서 가져올 급여 데이터가 없습니다.")
    monthly: dict[str, dict] = {}
    overlap_conflicts = []
    for period, candidates in monthly_candidates.items():
        selected = max(candidates, key=lambda record: _legacy_source_priority(record["filename"]))
        monthly[period] = selected
        if len(candidates) > 1:
            overlap_conflicts.append(
                {
                    "period": period,
                    "selected": selected["filename"],
                    "alternatives": sorted(
                        candidate["filename"] for candidate in candidates if candidate is not selected
                    ),
                }
            )
    compensation: dict[str, dict] = {}
    salary_conflicts = []
    for effective_date, candidates in compensation_candidates.items():
        selected = max(candidates, key=lambda record: _legacy_source_priority(record["filename"]))
        compensation[effective_date] = selected
        if len(candidates) > 1:
            salary_conflicts.append(
                {
                    "effective_date": effective_date,
                    "selected": selected["filename"],
                    "alternatives": sorted(
                        candidate["filename"] for candidate in candidates if candidate is not selected
                    ),
                }
            )
    return {
        "records": [monthly[key] for key in sorted(monthly)],
        "compensation": [compensation[key] for key in sorted(compensation)],
        "duplicate_months": duplicate_months,
        "duplicate_salaries": duplicate_salaries,
        "overlap_conflicts": overlap_conflicts,
        "salary_conflicts": salary_conflicts,
    }


def legacy_status(db_path: Path, plan: dict) -> dict:
    conflicts: list[str] = []
    ready_records = []
    skipped_records = []
    ready_compensation = []
    skipped_compensation = []
    with database(db_path) as connection:
        for record in plan["records"]:
            existing = connection.execute(
                "SELECT id FROM payroll_imports WHERE period = ? AND kind = 'salary'",
                (record["period"],),
            ).fetchall()
            if not existing:
                ready_records.append(record)
                continue
            if len(existing) != 1:
                conflicts.append(record["period"])
                continue
            current_items = connection.execute(
                "SELECT label, amount FROM payroll_items WHERE import_id = ? ORDER BY id",
                (existing[0]["id"],),
            ).fetchall()
            current = [(item["label"], item["amount"]) for item in current_items]
            incoming = [(item["label"], item["amount"]) for item in record["items"]]
            if current == incoming:
                skipped_records.append(record["period"])
            else:
                conflicts.append(record["period"])

        for record in plan["compensation"]:
            existing = connection.execute(
                "SELECT annual_salary FROM compensation_history WHERE effective_date = ?",
                (record["effective_date"],),
            ).fetchall()
            if not existing:
                ready_compensation.append(record)
            elif all(item["annual_salary"] == record["annual_salary"] for item in existing):
                skipped_compensation.append(record["effective_date"])
            else:
                conflicts.append(record["effective_date"])

    return {
        "records": ready_records,
        "compensation": ready_compensation,
        "skipped_periods": skipped_records,
        "skipped_compensation": skipped_compensation,
        "conflicts": sorted(set(conflicts)),
    }


def import_legacy_workbooks(db_path: Path, files: object) -> dict:
    plan = parse_legacy_workbooks(files)
    status = legacy_status(db_path, plan)
    if status["conflicts"]:
        raise ValueError(
            "기존 기록과 값이 다른 기간이 있습니다: %s. 기존 기록을 검토하거나 삭제한 뒤 다시 시도하세요."
            % ", ".join(status["conflicts"])
        )
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    imported_periods = []
    with database(db_path) as connection:
        for record in status["records"]:
            digest = hashlib.sha256(
                (record["source_digest"] + "\0" + record["period"]).encode("utf-8")
            ).hexdigest()
            cursor = connection.execute(
                "INSERT INTO payroll_imports(period, kind, filename, content_hash, imported_at) "
                "VALUES (?, 'salary', ?, ?, ?)",
                (record["period"], "엑셀 이관: " + record["filename"], digest, now),
            )
            connection.executemany(
                "INSERT INTO payroll_items(import_id, label, amount) VALUES (?, ?, ?)",
                [(int(cursor.lastrowid), item["label"], item["amount"]) for item in record["items"]],
            )
            imported_periods.append(record["period"])
        for record in status["compensation"]:
            connection.execute(
                "INSERT INTO compensation_history(effective_date, annual_salary, description, created_at) "
                "VALUES (?, ?, ?, ?)",
                (record["effective_date"], record["annual_salary"], record["description"], now),
            )
    return {
        "imported_periods": imported_periods,
        "skipped_periods": status["skipped_periods"],
        "imported_compensation": len(status["compensation"]),
        "skipped_compensation": status["skipped_compensation"],
        "duplicate_months": plan["duplicate_months"],
        "duplicate_salaries": plan["duplicate_salaries"],
    }


def save_import(
    db_path: Path,
    period: str,
    kind: str,
    filename: str,
    content: str,
    items: list[dict],
) -> int:
    if not isinstance(period, str):
        raise ValueError("급여월을 YYYY-MM 형식으로 입력하세요.")
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", period):
        raise ValueError("급여월을 YYYY-MM 형식으로 입력하세요.")
    if not isinstance(kind, str) or kind not in ("salary", "bonus"):
        raise ValueError("급여 유형이 올바르지 않습니다.")
    if not isinstance(filename, str):
        raise ValueError("파일명이 올바르지 않습니다.")
    if not isinstance(content, str):
        raise ValueError("HTML 파일 내용이 올바르지 않습니다.")
    if not isinstance(items, list) or not items or len(items) > MAX_ITEMS:
        raise ValueError("저장할 항목은 1개 이상 500개 이하여야 합니다.")

    checked: list[tuple[str, int]] = []
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("급여 항목 형식이 올바르지 않습니다.")
        label_value = item.get("label", "")
        if not isinstance(label_value, str):
            raise ValueError("급여 항목명이 올바르지 않습니다.")
        label = label_value.strip()
        amount = item.get("amount")
        if not label or len(label) > 120:
            raise ValueError("급여 항목명은 1~120자로 입력하세요.")
        if isinstance(amount, bool) or not isinstance(amount, int) or abs(amount) > MAX_AMOUNT:
            raise ValueError("금액은 -1조 이상 1조 이하의 정수로 입력하세요.")
        checked.append((label, amount))

    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    safe_filename = Path(filename.replace("\\", "/")).name[:200] or "업로드 파일"
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    try:
        with database(db_path) as connection:
            cursor = connection.execute(
                "INSERT INTO payroll_imports(period, kind, filename, content_hash, imported_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (period, kind, safe_filename, digest, now),
            )
            import_id = int(cursor.lastrowid)
            connection.executemany(
                "INSERT INTO payroll_items(import_id, label, amount) VALUES (?, ?, ?)",
                [(import_id, label, amount) for label, amount in checked],
            )
            return import_id
    except sqlite3.IntegrityError as exc:
        if "content_hash" in str(exc):
            raise ValueError("이미 가져온 파일입니다.") from exc
        raise


def read_data(db_path: Path) -> dict:
    with database(db_path) as connection:
        imports = connection.execute(
            "SELECT id, period, kind, filename, imported_at FROM payroll_imports "
            "ORDER BY period DESC, id DESC"
        ).fetchall()
        result_imports = []
        for record in imports:
            items = connection.execute(
                "SELECT id, label, amount FROM payroll_items WHERE import_id = ? ORDER BY id",
                (record["id"],),
            ).fetchall()
            result_imports.append(
                {
                    "id": record["id"],
                    "period": record["period"],
                    "kind": record["kind"],
                    "filename": record["filename"],
                    "imported_at": record["imported_at"],
                    "items": [dict(item) for item in items],
                    "total": sum(item["amount"] for item in items),
                }
            )
        history = connection.execute(
            "SELECT id, effective_date, annual_salary, description "
            "FROM compensation_history ORDER BY effective_date DESC, id DESC"
        ).fetchall()
    return {"imports": result_imports, "compensation": [dict(record) for record in history]}


def add_compensation(db_path: Path, effective_date: str, annual_salary: int, description: str) -> int:
    if not isinstance(effective_date, str):
        raise ValueError("적용일을 YYYY-MM-DD 형식으로 입력하세요.")
    try:
        datetime.strptime(effective_date, "%Y-%m-%d")
    except (TypeError, ValueError) as exc:
        raise ValueError("적용일을 YYYY-MM-DD 형식으로 입력하세요.") from exc
    if isinstance(annual_salary, bool) or not isinstance(annual_salary, int) or not 0 < annual_salary <= MAX_AMOUNT:
        raise ValueError("연봉은 1 이상의 정수로 입력하세요.")
    if not isinstance(description, str) or len(description) > 120:
        raise ValueError("설명은 120자 이내로 입력하세요.")
    with database(db_path) as connection:
        cursor = connection.execute(
            "INSERT INTO compensation_history(effective_date, annual_salary, description, created_at) "
            "VALUES (?, ?, ?, ?)",
            (effective_date, annual_salary, description.strip(), datetime.now().astimezone().isoformat(timespec="seconds")),
        )
        return int(cursor.lastrowid)


def export_csv(db_path: Path) -> bytes:
    data = read_data(db_path)
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow(["종류", "적용일/급여월", "항목", "금액", "설명/파일"])
    def safe_text(value: str) -> str:
        if value.lstrip().startswith(("=", "+", "-", "@")):
            return "'" + value
        return value

    for record in data["imports"]:
        for item in record["items"]:
            writer.writerow(
                [
                    "보너스" if record["kind"] == "bonus" else "급여",
                    record["period"],
                    safe_text(item["label"]),
                    item["amount"],
                    safe_text(record["filename"]),
                ]
            )
    for record in data["compensation"]:
        writer.writerow(
            ["연봉", record["effective_date"], "연봉", record["annual_salary"], safe_text(record["description"])]
        )
    return ("\ufeff" + buffer.getvalue()).encode("utf-8")


def backup_database(db_path: Path) -> bytes:
    with tempfile.TemporaryDirectory(prefix="payslip-backup-") as directory:
        backup_path = Path(directory) / "payslip.sqlite3"
        source = connect_db(db_path)
        target = sqlite3.connect(backup_path)
        try:
            source.backup(target)
        finally:
            target.close()
            source.close()
        return backup_path.read_bytes()


class PayslipHandler(BaseHTTPRequestHandler):
    db_path = default_db_path()

    def log_message(self, format: str, *args: object) -> None:
        sys.stderr.write("%s - %s\n" % (self.address_string(), format % args))

    def _send(self, status: int, body: bytes, content_type: str = "application/json; charset=utf-8") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'",
        )
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, value: object) -> None:
        self._send(status, json.dumps(value, ensure_ascii=False).encode("utf-8"))

    def _request_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0 or length > MAX_BODY_BYTES:
            raise ValueError("요청 크기가 올바르지 않습니다.")
        if self.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json":
            raise ValueError("JSON 요청만 허용됩니다.")
        payload = json.loads(self.rfile.read(length).decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("요청 형식이 올바르지 않습니다.")
        return payload

    def _check_origin(self) -> bool:
        expected_host = "%s:%s" % (HOST, PORT)
        if self.headers.get("Host", "") != expected_host:
            self._json(403, {"error": "허용되지 않은 Host 요청입니다."})
            return False
        origin = self.headers.get("Origin")
        if origin and origin not in ("http://%s" % expected_host,):
            self._json(403, {"error": "허용되지 않은 Origin 요청입니다."})
            return False
        return True

    def do_GET(self) -> None:
        if not self._check_origin():
            return
        path = urlparse(self.path).path
        if path == "/api/data":
            self._json(200, read_data(self.db_path))
        elif path == "/api/export.csv":
            body = export_csv(self.db_path)
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Disposition", 'attachment; filename="payslip-export.csv"')
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        elif path == "/api/backup.db":
            body = backup_database(self.db_path)
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.sqlite3")
            self.send_header("Content-Disposition", 'attachment; filename="payslip-backup.sqlite3"')
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        elif path == "/":
            self._serve_static("index.html", "text/html; charset=utf-8")
        elif path in ("/app.js", "/styles.css"):
            self._serve_static(path[1:], "text/javascript; charset=utf-8" if path.endswith(".js") else "text/css; charset=utf-8")
        else:
            self._json(404, {"error": "요청한 경로를 찾을 수 없습니다."})

    def _serve_static(self, filename: str, content_type: str) -> None:
        try:
            body = (STATIC_DIR / filename).read_bytes()
        except OSError:
            self._json(404, {"error": "화면 파일을 찾을 수 없습니다."})
            return
        self._send(200, body, content_type)

    def do_POST(self) -> None:
        if not self._check_origin():
            return
        try:
            payload = self._request_json()
            path = urlparse(self.path).path
            if path == "/api/preview":
                content, _ = decode_html_upload(payload.get("content_base64"))
                self._json(200, {**parse_statement_metadata(content), **parse_html(content)})
            elif path == "/api/legacy/preview":
                plan = parse_legacy_workbooks(payload.get("files"))
                status = legacy_status(self.db_path, plan)
                self._json(
                    200,
                    {
                        "records": [
                            {
                                "period": record["period"],
                                "filename": record["filename"],
                                "item_count": len(record["items"]),
                                "total": record["total"],
                            }
                            for record in status["records"]
                        ],
                        "compensation": [
                            {
                                "effective_date": record["effective_date"],
                                "annual_salary": record["annual_salary"],
                                "filename": record.get("filename", ""),
                            }
                            for record in status["compensation"]
                        ],
                        "skipped_periods": status["skipped_periods"],
                        "skipped_compensation": status["skipped_compensation"],
                        "conflicts": status["conflicts"],
                        "duplicate_months": plan["duplicate_months"],
                        "duplicate_salaries": plan["duplicate_salaries"],
                        "overlap_conflicts": plan["overlap_conflicts"],
                        "salary_conflicts": plan["salary_conflicts"],
                    },
                )
            elif path == "/api/legacy/import":
                self._json(200, import_legacy_workbooks(self.db_path, payload.get("files")))
            elif path == "/api/imports":
                content, _ = decode_html_upload(payload.get("content_base64"))
                metadata = parse_statement_metadata(content)
                import_id = save_import(
                    self.db_path,
                    metadata["period"],
                    metadata["kind"],
                    payload.get("filename", ""),
                    content,
                    payload.get("items", []),
                )
                self._json(201, {"id": import_id})
            elif path == "/api/compensation":
                record_id = add_compensation(
                    self.db_path,
                    payload.get("effective_date", ""),
                    payload.get("annual_salary"),
                    payload.get("description", ""),
                )
                self._json(201, {"id": record_id})
            else:
                self._json(404, {"error": "요청한 경로를 찾을 수 없습니다."})
        except (ValueError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            self._json(400, {"error": str(exc) or "요청 형식이 올바르지 않습니다."})
        except sqlite3.IntegrityError as exc:
            self._json(409, {"error": str(exc)})

    def do_DELETE(self) -> None:
        if not self._check_origin():
            return
        path = urlparse(self.path).path
        match = re.fullmatch(r"/api/(imports|compensation)/(\d+)", path)
        if not match:
            self._json(404, {"error": "요청한 경로를 찾을 수 없습니다."})
            return
        table = "payroll_imports" if match.group(1) == "imports" else "compensation_history"
        with database(self.db_path) as connection:
            cursor = connection.execute("DELETE FROM %s WHERE id = ?" % table, (int(match.group(2)),))
        if cursor.rowcount == 0:
            self._json(404, {"error": "삭제할 기록을 찾을 수 없습니다."})
        else:
            self._json(200, {"deleted": True})


def main() -> None:
    initialize_db()
    server = ThreadingHTTPServer((HOST, PORT), PayslipHandler)
    url = "http://%s:%s" % (HOST, PORT)
    print("급여 기록 앱 실행: %s" % url)
    print("데이터베이스: %s" % default_db_path())
    try:
        webbrowser.open(url)
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n앱을 종료합니다.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
