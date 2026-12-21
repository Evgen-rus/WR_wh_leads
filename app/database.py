from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy import (
    JSON,
    Column,
    DateTime,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    create_engine,
    func,
    select,
    text,
    update,
)
from sqlalchemy.exc import SQLAlchemyError

from app.config import DATABASE_URL

engine = create_engine(DATABASE_URL, pool_pre_ping=True)
metadata = MetaData()

provider_leads = Table(
    "provider_leads",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column(
        "received_at",
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    ),
    Column("lead_uid", String(128), nullable=True),
    Column("site", String(255), nullable=True),
    Column("request_format", String(32), nullable=False),
    Column("payload", JSON, nullable=False),
    Column("headers", JSON, nullable=False),
    Column("email_status", String(32), nullable=False, server_default="pending"),
    Column("email_attempts", Integer, nullable=False, server_default="0"),
    Column("email_last_error", Text, nullable=True),
    Column("email_sent_at", DateTime(timezone=True), nullable=True),
    Column("email_sender", String(320), nullable=True),
    Column("email_evening_retry_at", DateTime(timezone=True), nullable=True),
)

leadgost = Table(
    "leadgost_delivery", metadata,
    Column("lead_id", Integer, primary_key=True, autoincrement=False),
    Column("channel", String(32)),
    Column("status", String(32), nullable=False),
    Column("attempts", Integer, nullable=False, server_default="0"),
    Column("next_at", DateTime(timezone=True)),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("error", String(100)),
)

yandex_email_rotation = Table(
    "yandex_email_rotation",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("sender_index", Integer, nullable=False),
    Column("sent_count", Integer, nullable=False),
    Column("recipient_retry_at", DateTime(timezone=True), nullable=True),
    Column("recipient_backoff_step", Integer, nullable=False, server_default="0"),
)


def ensure_database() -> None:
    metadata.create_all(engine)
    # Safe migration for already-created table.
    alter_statements = [
        "ALTER TABLE provider_leads ADD COLUMN IF NOT EXISTS email_status VARCHAR(32) NOT NULL DEFAULT 'pending'",
        "ALTER TABLE provider_leads ADD COLUMN IF NOT EXISTS email_attempts INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE provider_leads ADD COLUMN IF NOT EXISTS email_last_error TEXT",
        "ALTER TABLE provider_leads ADD COLUMN IF NOT EXISTS email_sent_at TIMESTAMPTZ",
        "ALTER TABLE provider_leads ADD COLUMN IF NOT EXISTS email_sender VARCHAR(320)",
        "ALTER TABLE provider_leads ADD COLUMN IF NOT EXISTS email_evening_retry_at TIMESTAMPTZ",
        "ALTER TABLE yandex_email_rotation ADD COLUMN IF NOT EXISTS recipient_retry_at TIMESTAMPTZ",
        "ALTER TABLE yandex_email_rotation ADD COLUMN IF NOT EXISTS recipient_backoff_step INTEGER NOT NULL DEFAULT 0",
    ]
    deduplicate_existing_lead_uids_sql = """
    WITH ranked AS (
        SELECT
            id,
            row_number() OVER (
                PARTITION BY lead_uid
                ORDER BY id ASC
            ) AS rn
        FROM provider_leads
        WHERE lead_uid IS NOT NULL
          AND lead_uid <> ''
    )
    UPDATE provider_leads AS pl
    SET lead_uid = NULL
    FROM ranked
    WHERE pl.id = ranked.id
      AND ranked.rn > 1
    """
    create_unique_index_sql = """
    CREATE UNIQUE INDEX IF NOT EXISTS uq_provider_leads_lead_uid_not_empty
    ON provider_leads (lead_uid)
    WHERE lead_uid IS NOT NULL AND lead_uid <> ''
    """
    with engine.begin() as connection:
        for stmt in alter_statements:
            connection.execute(text(stmt))
        connection.execute(text(deduplicate_existing_lead_uids_sql))
        connection.execute(text(create_unique_index_sql))


EXCLUSION_REASON = "capreg.ru исключён из рассылки — сайт не относится к Эстейт Лиге"
UNASSIGNED_REASON = "Для домена не назначен канал API"


def delivery_excluded(site, page):
    for value in (site, page):
        raw = str(value or "").strip()
        try:
            host = urlsplit(raw if "://" in raw or raw.startswith("//") else "//" + raw).hostname
        except ValueError:
            continue
        domain = (host or "").rstrip(".")
        if domain == "capreg.ru" or domain.endswith(".capreg.ru"):
            return True
    return False


def save_lead(payload: dict[str, Any], headers: dict[str, Any], request_format: str) -> tuple[int, bool]:
    lead_uid = str(payload.get("uuid") or payload.get("vid") or "").strip()
    site = str(payload.get("site") or "")
    excluded = delivery_excluded(site, payload.get("page"))

    stmt = (
        pg_insert(provider_leads)
        .values(
            lead_uid=lead_uid or None,
            site=site or None,
            request_format=request_format,
            payload=payload,
            headers=headers,
            email_status="excluded" if excluded else "pending",
            email_attempts=0,
            email_last_error=EXCLUSION_REASON if excluded else None,
            email_sent_at=None,
        )
        .on_conflict_do_nothing(
            index_elements=[provider_leads.c.lead_uid],
            index_where=text("lead_uid IS NOT NULL AND lead_uid <> ''"),
        )
        .returning(provider_leads.c.id)
    )

    try:
        with engine.begin() as connection:
            inserted_id = connection.execute(stmt).scalar_one_or_none()
            if inserted_id is not None:
                return int(inserted_id), False
            if not lead_uid:
                raise RuntimeError("Lead insert returned no id for payload without lead_uid")
            existing_id = connection.execute(
                select(provider_leads.c.id)
                .where(provider_leads.c.lead_uid == lead_uid)
                .order_by(provider_leads.c.id.asc())
                .limit(1)
            ).scalar_one_or_none()
            if existing_id is None:
                raise RuntimeError(f"Lead conflict found, but existing id is missing for lead_uid={lead_uid}")
    except SQLAlchemyError as exc:
        raise RuntimeError(f"Database write failed: {exc}") from exc

    return int(existing_id), True


def requeue_processing_email_leads() -> int:
    stmt = (
        update(provider_leads)
        .where(provider_leads.c.email_status == "processing")
        .values(email_status="pending")
    )
    with engine.begin() as connection:
        result = connection.execute(stmt)
    return int(result.rowcount or 0)


def claim_pending_email_leads(batch_size: int, max_attempts: int) -> list[dict[str, Any]]:
    claim_sql = text(
        """
        WITH claimed AS (
            SELECT id
            FROM provider_leads
            WHERE email_status = 'pending'
              AND email_attempts < :max_attempts
            ORDER BY id ASC
            FOR UPDATE SKIP LOCKED
            LIMIT :batch_size
        )
        UPDATE provider_leads AS pl
        SET email_status = 'processing'
        FROM claimed
        WHERE pl.id = claimed.id
        RETURNING
            pl.id,
            pl.lead_uid,
            pl.site,
            pl.payload,
            pl.received_at,
            pl.email_attempts
        """
    )
    with engine.begin() as connection:
        rows = connection.execute(
            claim_sql,
            {"max_attempts": max_attempts, "batch_size": batch_size},
        ).mappings().all()
    return [dict(row) for row in rows]


@contextmanager
def lock_yandex_rotation():
    with engine.begin() as connection:
        connection.execute(
            pg_insert(yandex_email_rotation).values(id=1, sender_index=0, sent_count=0)
            .on_conflict_do_nothing(index_elements=[yandex_email_rotation.c.id])
        )
        state = connection.execute(
            select(yandex_email_rotation, _recipient_on_hold().label("recipient_paused"))
            .where(yandex_email_rotation.c.id == 1).with_for_update()
        ).one()
        yield connection, state


def _recipient_on_hold():
    return yandex_email_rotation.c.recipient_retry_at > func.now()


def yandex_recipient_is_paused() -> bool:
    with engine.connect() as connection:
        return bool(connection.execute(select(_recipient_on_hold()).where(yandex_email_rotation.c.id == 1)).scalar())


def claim_evening_yandex_retry(max_attempts: int, now: datetime) -> dict[str, Any] | None:
    if max_attempts <= 0 or now.astimezone(ZoneInfo("Asia/Novosibirsk")).hour < 18:
        return None

    leads = provider_leads.c
    queued = provider_leads.alias("queued").c
    queue_busy = select(queued.id).where(queued.email_status.in_(("pending", "processing"))).exists()
    candidate = (
        select(leads.id)
        .where(
            leads.email_status == "failed",
            leads.email_attempts > 0,
            leads.email_sent_at.is_(None),
            leads.email_evening_retry_at.is_(None),
            leads.email_last_error.like("%(450,%"),
            leads.email_last_error.ilike("%recipient%rate limit%"),
            ~queue_busy,
        )
        .order_by(leads.id)
        .limit(1)
        .with_for_update(skip_locked=True)
        .scalar_subquery()
    )
    with lock_yandex_rotation() as (connection, state):
        if state.recipient_paused:
            return None
        row = connection.execute(
            update(provider_leads).where(leads.id == candidate)
            .values(email_status="processing", email_attempts=max_attempts - 1, email_evening_retry_at=func.now())
            .returning(leads.id, leads.payload, leads.received_at, leads.email_attempts)
        ).mappings().one_or_none()
    return dict(row) if row is not None else None


def defer_yandex_email(connection, lead_id: int, error: str | None = None) -> None:
    connection.execute(
        update(provider_leads).where(provider_leads.c.id == lead_id, provider_leads.c.email_status == "uncertain")
        .values(email_status="pending", email_last_error=error)
    )


def pause_yandex_recipient(connection, retry_at: datetime, next_step: int) -> None:
    connection.execute(
        update(yandex_email_rotation).where(yandex_email_rotation.c.id == 1)
        .values(recipient_retry_at=retry_at, recipient_backoff_step=next_step)
    )


def reserve_yandex_email(lead_id: int) -> bool:
    # Make the in-flight status durable before SMTP so a crash cannot requeue it.
    with engine.begin() as connection:
        result = connection.execute(
            update(provider_leads)
            .where(provider_leads.c.id == lead_id, provider_leads.c.email_status == "processing")
            .values(email_status="uncertain", email_last_error="Check SMTP delivery before retrying")
        )
        return result.rowcount == 1


def complete_yandex_email(connection, lead_id: int, sender_index: int, sent_count: int, sender: str) -> None:
    result = connection.execute(_email_sent_update(lead_id, "uncertain", sender))
    if result.rowcount != 1:
        raise RuntimeError(f"Missing in-flight Yandex email state for lead_id={lead_id}")
    connection.execute(
        update(yandex_email_rotation).where(yandex_email_rotation.c.id == 1)
        .values(sender_index=sender_index, sent_count=sent_count, recipient_retry_at=None, recipient_backoff_step=0)
    )


def _email_sent_update(lead_id: int, previous_status: str, sender: str):
    stmt = (
        update(provider_leads)
        .where(provider_leads.c.id == lead_id)
        .where(provider_leads.c.email_status == previous_status)
        .values(
            email_status="sent",
            email_sent_at=func.now(),
            email_sender=sender,
            email_last_error=None,
        )
    )
    return stmt


def mark_email_sent(lead_id: int, sender: str) -> None:
    with engine.begin() as connection:
        connection.execute(_email_sent_update(lead_id, "processing", sender))


def mark_email_failed(lead_id: int, error_message: str, final: bool, *, previous_status: str = "processing") -> None:
    next_status = "failed" if final else "pending"
    stmt = (
        update(provider_leads)
        .where(provider_leads.c.id == lead_id)
        .where(provider_leads.c.email_status == previous_status)
        .values(
            email_status=next_status,
            email_attempts=provider_leads.c.email_attempts + 1,
            email_last_error=error_message[:2000],
        )
    )
    with engine.begin() as connection:
        connection.execute(stmt)

