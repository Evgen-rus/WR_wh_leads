from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from dotenv import load_dotenv
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from sqlalchemy import and_, or_, select

from app.config import CITY_LEADS, EMAIL_TIMEZONE_LABEL
from app.database import EXCLUSION_REASON, UNASSIGNED_REASON, engine, leadgost, provider_leads

SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
HEADER = [
    "Дата определения",
    "Имя",
    "Город",
    "Часовой пояс",
    "Телефон",
    "utm_term",
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_content",
    "yclid",
    "URL",
    "Статус почта",
    "Статус API",
]
MONTH_NAMES_RU = {
    1: "Январь",
    2: "Февраль",
    3: "Март",
    4: "Апрель",
    5: "Май",
    6: "Июнь",
    7: "Июль",
    8: "Август",
    9: "Сентябрь",
    10: "Октябрь",
    11: "Ноябрь",
    12: "Декабрь",
}
LOGGER = logging.getLogger("export_leads_to_sheet")
MSK_TZ = timezone(timedelta(hours=3))
CHECKPOINT_DIRECTORY = Path("logs")


@dataclass
class LeadRow:
    lead_uid: str
    row_values: list[str]
    email_status_text: str
    status_only_sheet_titles: tuple[str, ...] = ()
    api_status_text: str = ""


@dataclass(frozen=True)
class SheetRowRef:
    sheet_title: str
    row_number: int
    email_status_text: str = ""
    api_status_text: str = ""


def _configure_logger() -> None:
    if LOGGER.handlers:
        return

    log_path_raw = (os.getenv("EXPORT_LEADS_LOG_PATH") or "logs/export_leads_to_sheet.log").strip()
    log_path = Path(log_path_raw)
    if not log_path.is_absolute():
        log_path = Path.cwd() / log_path
    log_path.parent.mkdir(parents=True, exist_ok=True)

    formatter = logging.Formatter("%(asctime)s | %(levelname)s | %(message)s")
    file_handler = RotatingFileHandler(
        log_path,
        maxBytes=10 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)

    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)

    LOGGER.setLevel(logging.INFO)
    LOGGER.addHandler(file_handler)
    LOGGER.addHandler(console_handler)
    LOGGER.propagate = False
    LOGGER.info("Логгер инициализирован: path=%s", str(log_path))


def _retry_google_call(operation_name: str, func, *args, **kwargs):
    retries = 5
    delay = 1.0
    for attempt in range(1, retries + 1):
        try:
            return func(*args, **kwargs).execute()
        except HttpError as exc:
            status = getattr(exc.resp, "status", None)
            if status in {429, 500, 502, 503, 504} and attempt < retries:
                LOGGER.warning(
                    "Google API retry: op=%s attempt=%s/%s status=%s wait=%.1fs",
                    operation_name,
                    attempt,
                    retries,
                    status,
                    delay,
                )
                time.sleep(delay)
                delay = min(delay * 2, 16)
                continue
            LOGGER.error(
                "Google API failed: op=%s attempt=%s/%s status=%s error=%s",
                operation_name,
                attempt,
                retries,
                status,
                exc,
            )
            raise
        except Exception as exc:
            if attempt < retries:
                LOGGER.warning(
                    "Retry after generic error: op=%s attempt=%s/%s wait=%.1fs error=%s",
                    operation_name,
                    attempt,
                    retries,
                    delay,
                    exc,
                )
                time.sleep(delay)
                delay = min(delay * 2, 16)
                continue
            LOGGER.error(
                "Operation failed: op=%s attempt=%s/%s error=%s",
                operation_name,
                attempt,
                retries,
                exc,
            )
            raise
    raise RuntimeError(f"Google API call failed: {operation_name}")


def _required_env(name: str) -> str:
    value = (os.getenv(name) or "").strip()
    if not value:
        raise RuntimeError(f"{name} is not set")
    return value


def _build_sheets_service():
    credentials_file = _required_env("GOOGLE_CREDENTIALS_FILE")
    credentials = service_account.Credentials.from_service_account_file(
        credentials_file,
        scopes=SCOPES,
    )
    return build("sheets", "v4", credentials=credentials)


def _sheet_title_for_datetime(dt: datetime) -> str:
    msk_dt = dt.astimezone(MSK_TZ)
    month_name = MONTH_NAMES_RU[msk_dt.month]
    return f"{month_name} {msk_dt.year}"


def _current_sheet_title(now_utc: datetime) -> str:
    return _sheet_title_for_datetime(now_utc)


def _previous_sheet_title(now_utc: datetime) -> str:
    current_month_start = now_utc.astimezone(MSK_TZ).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    previous_month_dt = current_month_start - timedelta(days=1)
    return _sheet_title_for_datetime(previous_month_dt)


def _extract_uid_from_name(name_cell: str) -> str:
    text = (name_cell or "").strip()
    prefix = "Гость #"
    if text.startswith(prefix):
        return text[len(prefix) :].strip()
    return ""


def _safe_text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _extract_first_phone(payload: dict[str, Any]) -> str:
    phones = payload.get("phones")
    if isinstance(phones, list) and phones:
        return _safe_text(phones[0])
    return ""


def _get_utm_value(payload: dict[str, Any], key: str) -> str:
    utm_payload = payload.get("utm")
    if isinstance(utm_payload, dict):
        value = utm_payload.get(key)
        if value not in (None, ""):
            return _safe_text(value)

    page_url = _safe_text(payload.get("page"))
    if page_url:
        parsed_qs = parse_qs(urlsplit(page_url).query)
        values = parsed_qs.get(key) or []
        if values:
            return _safe_text(values[0])
    return ""


def _format_identification_time(payload: dict[str, Any], received_at: Any) -> str:
    source_time = payload.get("time")
    if source_time is not None:
        try:
            parsed = datetime.fromtimestamp(int(str(source_time)), tz=timezone.utc)
            return parsed.astimezone(MSK_TZ).replace(tzinfo=None).isoformat(sep=" ")
        except (TypeError, ValueError, OverflowError):
            pass
    if isinstance(received_at, datetime):
        if received_at.tzinfo is None:
            return received_at.isoformat(sep=" ")
        return received_at.astimezone(MSK_TZ).replace(tzinfo=None).isoformat(sep=" ")
    return datetime.now().isoformat(sep=" ")


def _fetch_recent_leads(
    now_utc: datetime, lookback_hours: int, last_export_at: datetime | None = None
) -> list[LeadRow]:
    lookback = timedelta(hours=lookback_hours)
    cutoff = now_utc - lookback
    sent_cutoff = min(now_utc, last_export_at or now_utc) - lookback
    leads = provider_leads.c
    stmt = (
        select(
            leads.lead_uid,
            leads.payload,
            leads.received_at,
            leads.email_status,
            leads.email_sender,
            leads.email_last_error,
            leadgost.c.error,
            leadgost.c.status,
            leadgost.c.channel,
            (leads.received_at < cutoff).label("status_only"),
        )
        .outerjoin(leadgost, leadgost.c.lead_id == leads.id)
        .where(
            or_(
                leads.received_at >= cutoff,
                leadgost.c.updated_at >= sent_cutoff,
                and_(
                    leads.email_status == "sent",
                    leads.email_sent_at >= sent_cutoff,
                    leads.email_sender.is_not(None),
                    leads.email_sender != "",
                ),
            )
        )
        .order_by(leads.received_at.asc(), leads.id.asc())
    )
    with engine.begin() as connection:
        rows = connection.execute(stmt).mappings().all()

    result: list[LeadRow] = []
    skipped_without_uid = 0
    for row in rows:
        lead_uid = _safe_text(row.get("lead_uid"))
        if not lead_uid:
            skipped_without_uid += 1
            continue

        email_status_text = _safe_text(row.get("email_status"))
        if email_status_text == "excluded":
            email_status_text = f"Не отправлено · {row['email_last_error'] or EXCLUSION_REASON}"
        sender = _safe_text(row.get("email_sender"))
        if email_status_text == "sent" and sender:
            email_status_text = f"sent · {sender}"

        api_status = row["status"] or ""
        if api_status == "excluded":
            api_status = f"Не отправлено · {row['error'] or EXCLUSION_REASON}"
        elif api_status == "unassigned":
            api_status = row["error"] or UNASSIGNED_REASON
        if row["channel"]:
            api_status += f" · {row['channel']}"
        if row["status_only"]:
            if sender or api_status:
                received_at = row["received_at"]
                if received_at.tzinfo is None:
                    received_at = received_at.replace(tzinfo=timezone.utc)
                received_msk = received_at.astimezone(MSK_TZ)
                # The first export can cross midnight at the end of the month.
                following_month = received_msk.replace(day=28) + timedelta(days=4)
                result.append(
                    LeadRow(
                        lead_uid=lead_uid,
                        row_values=[],
                        email_status_text=email_status_text,
                        api_status_text=api_status,
                        status_only_sheet_titles=(
                            _sheet_title_for_datetime(received_msk),
                            _sheet_title_for_datetime(following_month),
                        ),
                    )
                )
            continue

        payload = row.get("payload") or {}
        if not isinstance(payload, dict):
            payload = {"raw_payload": _safe_text(payload)}

        values = [
            _format_identification_time(payload, row.get("received_at")),
            f"Гость #{lead_uid}",
            _safe_text(CITY_LEADS),
            _safe_text(EMAIL_TIMEZONE_LABEL),
            _extract_first_phone(payload),
            _get_utm_value(payload, "utm_term"),
            _get_utm_value(payload, "utm_source"),
            _get_utm_value(payload, "utm_medium"),
            _get_utm_value(payload, "utm_campaign"),
            _get_utm_value(payload, "utm_content"),
            _get_utm_value(payload, "yclid"),
            _safe_text(payload.get("page")),
            email_status_text,
            api_status,
        ]
        result.append(LeadRow(lead_uid, values, email_status_text, api_status_text=api_status))

    LOGGER.info(
        "Лиды из БД: total=%s with_uid=%s skipped_without_uid=%s",
        len(rows),
        len(result),
        skipped_without_uid,
    )
    return result


def _ensure_sheet(service, spreadsheet_id: str, sheet_title: str) -> tuple[int, int, dict[str, int]]:
    spreadsheet = _retry_google_call(
        "spreadsheets.get",
        service.spreadsheets().get,
        spreadsheetId=spreadsheet_id,
    )
    widths = {s["properties"]["title"]: s["properties"].get("gridProperties", {}).get("columnCount", 0)
              for s in spreadsheet.get("sheets", [])}
    for sheet in spreadsheet.get("sheets", []):
        props = sheet.get("properties", {})
        if props.get("title") == sheet_title:
            row_count = int(props.get("gridProperties", {}).get("rowCount", 1000))
            LOGGER.info("Лист найден: title=%s sheet_id=%s row_count=%s", sheet_title, props.get("sheetId"), row_count)
            if widths[sheet_title] == 13:
                _retry_google_call(
                    "add API column", service.spreadsheets().batchUpdate, spreadsheetId=spreadsheet_id,
                    body={"requests": [{"appendDimension": {
                        "sheetId": props["sheetId"], "dimension": "COLUMNS", "length": 1,
                    }}]},
                )
                widths[sheet_title] = 14
            return int(props["sheetId"]), row_count, widths

    LOGGER.info("Лист отсутствует, создаю: title=%s", sheet_title)
    add_result = _retry_google_call(
        "spreadsheets.batchUpdate.addSheet",
        service.spreadsheets().batchUpdate,
        spreadsheetId=spreadsheet_id,
        body={
            "requests": [
                {
                    "addSheet": {
                        "properties": {
                            "title": sheet_title,
                            "gridProperties": {
                                "rowCount": 1001,
                                "columnCount": len(HEADER),
                            },
                        }
                    }
                }
            ]
        },
    )
    sheet_id = int(add_result["replies"][0]["addSheet"]["properties"]["sheetId"])
    _retry_google_call(
        "spreadsheets.values.update.header",
        service.spreadsheets().values().update,
        spreadsheetId=spreadsheet_id,
        range=f"'{sheet_title}'!A1:N1",
        valueInputOption="RAW",
        body={"values": [HEADER]},
    )
    LOGGER.info("Лист создан: title=%s sheet_id=%s", sheet_title, sheet_id)
    widths[sheet_title] = len(HEADER)
    return sheet_id, 1001, widths


def _read_existing_uid_map(service, spreadsheet_id, sheet_title, widths, updates):
    has_api = widths[sheet_title] >= 14
    status_range = "M1:N" if has_api else "M1:M"
    result = _retry_google_call(
        "spreadsheets.values.batchGet.uid_map",
        service.spreadsheets().values().batchGet,
        spreadsheetId=spreadsheet_id,
        ranges=[f"'{sheet_title}'!B2:B", f"'{sheet_title}'!{status_range}"],
    )
    ranges = result.get("valueRanges", [])
    name_values = (ranges[0].get("values") if len(ranges) > 0 else []) or []
    status_values = (ranges[1].get("values") if len(ranges) > 1 else []) or []
    header = status_values[0] if status_values else []
    if has_api:
        title = header[1] if len(header) > 1 else ""
        if title and title != HEADER[-1]:
            raise ValueError(f"Column N already in use on {sheet_title}")
        if not title:
            if any(len(values) > 1 and values[1] for values in status_values[1:]):
                raise ValueError(f"Unexpected data in column N on {sheet_title}")
            updates.append({"range": f"'{sheet_title}'!N1", "values": [[HEADER[-1]]]})
    status_values = status_values[1:]

    last_row = 1
    uid_to_row: dict[str, SheetRowRef] = {}
    max_len = max(len(name_values), len(status_values))
    for idx in range(max_len):
        row_number = idx + 2
        name_cell = name_values[idx][0] if idx < len(name_values) and name_values[idx] else ""
        status_cell = status_values[idx][0] if idx < len(status_values) and status_values[idx] else ""
        if name_cell or status_cell:
            last_row = row_number
        lead_uid = _extract_uid_from_name(name_cell)
        if lead_uid:
            pair = status_values[idx] if idx < len(status_values) else []
            api = _safe_text(pair[1]) if len(pair) > 1 else ""
            uid_to_row[lead_uid] = SheetRowRef(sheet_title, row_number, _safe_text(status_cell), api)

    LOGGER.info("Текущая карта листа: known_uids=%s last_row=%s", len(uid_to_row), last_row)
    return uid_to_row, last_row


def _ensure_enough_rows(service, spreadsheet_id: str, sheet_id: int, current_row_count: int, required_last_row: int) -> int:
    row_count = current_row_count
    added_blocks = 0
    while required_last_row > row_count:
        _retry_google_call(
            "spreadsheets.batchUpdate.appendDimension",
            service.spreadsheets().batchUpdate,
            spreadsheetId=spreadsheet_id,
            body={
                "requests": [
                    {
                        "appendDimension": {
                            "sheetId": sheet_id,
                            "dimension": "ROWS",
                            "length": 1000,
                        }
                    }
                ]
            },
        )
        row_count += 1000
        added_blocks += 1

    if added_blocks:
        LOGGER.info("Добавлены строки в лист: blocks=%s new_row_count=%s", added_blocks, row_count)
    return row_count


def export_recent_leads_to_google_sheet(*, now_utc: datetime | None = None) -> None:
    load_dotenv()
    _configure_logger()

    try:
        lookback_hours = int((os.getenv("EXPORT_LEADS_LOOKBACK_HOURS") or "48").strip())
    except ValueError:
        lookback_hours = 48
    if lookback_hours <= 0:
        lookback_hours = 48

    started = time.monotonic()
    spreadsheet_id = _required_env("GOOGLE_SHEET_ID")
    now_utc = now_utc or datetime.now(timezone.utc)
    # Keep successful sends eligible across an exporter outage.
    checkpoint = CHECKPOINT_DIRECTORY / f"sheets_export_{spreadsheet_id}.checkpoint"
    try:
        last_export_at = datetime.fromisoformat(checkpoint.read_text(encoding="ascii").strip())
    except FileNotFoundError:
        last_export_at = None
    sheet_title = _current_sheet_title(now_utc)
    previous_sheet_title = _previous_sheet_title(now_utc)
    LOGGER.info(
        "Старт выгрузки: spreadsheet_id=%s sheet_title=%s lookback_hours=%s",
        spreadsheet_id,
        sheet_title,
        lookback_hours,
    )

    service = _build_sheets_service()
    sheet_id, row_count, widths = _ensure_sheet(service, spreadsheet_id, sheet_title)
    status_updates = []
    existing_uid_refs, last_row = _read_existing_uid_map(service, spreadsheet_id, sheet_title, widths, status_updates)

    if previous_sheet_title in widths:
        previous_uid_map, _ = _read_existing_uid_map(service, spreadsheet_id, previous_sheet_title, widths, status_updates)
        for lead_uid, row_ref in previous_uid_map.items():
            existing_uid_refs.setdefault(lead_uid, row_ref)
        LOGGER.info(
            "Подключен предыдущий лист для дедупликации: title=%s known_uids=%s",
            previous_sheet_title,
            len(previous_uid_map),
        )
    else:
        LOGGER.info("Предыдущий лист для дедупликации не найден: title=%s", previous_sheet_title)

    leads = _fetch_recent_leads(now_utc, lookback_hours, last_export_at)
    historical_uid_maps: dict[str, dict[str, SheetRowRef]] = {}
    append_rows = []
    append_count = 0
    for lead in leads:
        row_ref = existing_uid_refs.get(lead.lead_uid)
        if lead.status_only_sheet_titles:
            if row_ref is None:
                for title in lead.status_only_sheet_titles:
                    if title in (sheet_title, previous_sheet_title):
                        continue
                    if title not in historical_uid_maps:
                        historical_uid_maps[title] = {}
                        if title in widths:
                            historical_uid_maps[title], _ = _read_existing_uid_map(
                                service, spreadsheet_id, title, widths, status_updates
                            )
                    row_ref = historical_uid_maps[title].get(lead.lead_uid)
                    if row_ref is not None:
                        break
            if row_ref is None:
                continue
        if row_ref:
            mail = lead.email_status_text
            if lead.status_only_sheet_titles and not (row_ref.email_status_text == "failed" and mail.startswith("sent · ")):
                mail = ""
            for column, value, current in (("M", mail, row_ref.email_status_text),
                                           ("N", lead.api_status_text, row_ref.api_status_text)):
                if value and value != current and (column == "M" or widths[row_ref.sheet_title] >= 14):
                    status_updates.append({
                        "range": f"'{row_ref.sheet_title}'!{column}{row_ref.row_number}",
                        "values": [[value]],
                    })
            continue

        append_rows.append(lead.row_values)
        append_count += 1
        existing_uid_refs[lead.lead_uid] = SheetRowRef(
            sheet_title=sheet_title,
            row_number=last_row + append_count,
        )

    if status_updates:
        _retry_google_call(
            "spreadsheets.values.batchUpdate.statuses",
            service.spreadsheets().values().batchUpdate,
            spreadsheetId=spreadsheet_id,
            body={
                "valueInputOption": "RAW",
                "data": status_updates,
            },
        )
        LOGGER.info("Обновлены статусы: rows=%s", len(status_updates))

    if append_rows:
        target_last_row = last_row + len(append_rows)
        row_count = _ensure_enough_rows(service, spreadsheet_id, sheet_id, row_count, target_last_row)
        _retry_google_call(
            "spreadsheets.values.append.new_rows",
            service.spreadsheets().values().append,
            spreadsheetId=spreadsheet_id,
            range=f"'{sheet_title}'!A:N",
            valueInputOption="RAW",
            insertDataOption="INSERT_ROWS",
            body={"values": append_rows},
        )
        LOGGER.info("Добавлены новые строки: rows=%s", len(append_rows))

    checkpoint.parent.mkdir(parents=True, exist_ok=True)
    temporary_checkpoint = checkpoint.with_suffix(".tmp")
    temporary_checkpoint.write_text(now_utc.isoformat(), encoding="ascii")
    temporary_checkpoint.replace(checkpoint)

    duration = time.monotonic() - started
    LOGGER.info(
        "Готово: sheet='%s' updated_statuses=%s appended_rows=%s row_count=%s duration_sec=%.2f",
        sheet_title,
        len(status_updates),
        len(append_rows),
        row_count,
        duration,
    )


if __name__ == "__main__":
    try:
        export_recent_leads_to_google_sheet()
    except Exception:
        LOGGER.exception("Фатальная ошибка при выгрузке лидов")
        raise
