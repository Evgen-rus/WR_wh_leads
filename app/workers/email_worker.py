from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone

from app.config import EMAIL_MAX_ATTEMPTS, EMAIL_POLL_INTERVAL_SECONDS, EMAIL_SEND_DELAY_SECONDS
from app.database import (
    claim_evening_yandex_retry,
    claim_pending_email_leads,
    complete_yandex_email,
    defer_yandex_email,
    lock_yandex_rotation,
    mark_email_failed,
    mark_email_sent,
    pause_yandex_recipient,
    requeue_processing_email_leads,
    reserve_yandex_email,
    yandex_recipient_is_paused,
)
from app.services.mailer import (
    YandexDeliveryUncertain,
    YandexRecipientRateLimited,
    YandexSenderRejected,
    get_yandex_rotation_senders,
    send_lead_email,
)
from app.utils.logging_utils import get_email_worker_logger

logger = get_email_worker_logger()
YANDEX_ROTATION_BATCH_SIZE = 290
YANDEX_RECIPIENT_BACKOFF_MINUTES = (5, 10, 20, 40)
_stop_event = threading.Event()
_worker_thread: threading.Thread | None = None


def start_email_worker() -> None:
    global _worker_thread
    if _worker_thread and _worker_thread.is_alive():
        return

    _stop_event.clear()
    recovered = requeue_processing_email_leads()
    if recovered:
        logger.warning("Recovered processing leads after restart: count=%s", recovered)
    _worker_thread = threading.Thread(target=_run_worker, name="email-worker", daemon=True)
    _worker_thread.start()
    logger.info("Email worker started")


def stop_email_worker() -> None:
    _stop_event.set()
    if _worker_thread and _worker_thread.is_alive():
        _worker_thread.join(timeout=3)
    logger.info("Email worker stopped")


def _run_worker() -> None:
    while not _stop_event.is_set():
        try:
            yandex_senders = get_yandex_rotation_senders()
            if yandex_senders and yandex_recipient_is_paused():
                _stop_event.wait(EMAIL_POLL_INTERVAL_SECONDS)
                continue
            # Claim one Yandex lead so a recipient limit leaves the rest of the queue untouched.
            leads = claim_pending_email_leads(batch_size=1 if yandex_senders else 20, max_attempts=EMAIL_MAX_ATTEMPTS)
            if not leads and yandex_senders:
                retry = claim_evening_yandex_retry(EMAIL_MAX_ATTEMPTS, datetime.now(timezone.utc))
                if retry is not None:
                    logger.info("Yandex evening retry: lead_id=%s", retry["id"])
                    leads = [retry]
            if not leads:
                _stop_event.wait(EMAIL_POLL_INTERVAL_SECONDS)
                continue

            for lead in leads:
                if _stop_event.is_set():
                    return
                _process_single_lead(lead, yandex_senders)
                _stop_event.wait(EMAIL_SEND_DELAY_SECONDS)
        except Exception as exc:
            logger.error("Email worker loop error: %s", exc)
            _stop_event.wait(EMAIL_POLL_INTERVAL_SECONDS)


def _process_single_lead(lead: dict, yandex_senders: tuple[tuple[str, str], ...] = ()) -> None:
    lead_id = int(lead["id"])
    attempts = int(lead.get("email_attempts") or 0)
    logger.info(
        "Lead email processing: lead_id=%s attempt=%s/%s", lead_id, attempts + 1, EMAIL_MAX_ATTEMPTS
    )
    if yandex_senders:
        try:
            _process_yandex_lead(lead, lead_id, attempts, yandex_senders)
        except Exception as exc:
            # Once reserved, a storage failure must not requeue an email SMTP may have accepted.
            mark_email_failed(lead_id, str(exc), final=attempts + 1 >= EMAIL_MAX_ATTEMPTS)
            logger.error("Yandex processing error: lead_id=%s error=%s", lead_id, exc)
        return

    try:
        sender = send_lead_email(lead)
        mark_email_sent(lead_id, sender)
        logger.info("Lead email sent: lead_id=%s", lead_id)
    except Exception as exc:
        _record_email_failure(lead_id, attempts, exc)


def _process_yandex_lead(lead, lead_id, attempts, senders) -> None:
    if not reserve_yandex_email(lead_id):
        return

    try:
        with lock_yandex_rotation() as (connection, state):
            if state.recipient_paused:
                defer_yandex_email(connection, lead_id)
                return
            index, sent_count = state.sender_index, state.sent_count
            for attempt in range(1, len(senders) + 1):
                sender = senders[index]
                try:
                    from_email = send_lead_email(lead, yandex_sender=sender)
                except YandexRecipientRateLimited as exc:
                    step = state.recipient_backoff_step
                    delay = YANDEX_RECIPIENT_BACKOFF_MINUTES[step]
                    retry_at = datetime.now(timezone.utc) + timedelta(minutes=delay)
                    next_step = min(step + 1, len(YANDEX_RECIPIENT_BACKOFF_MINUTES) - 1)
                    defer_yandex_email(connection, lead_id, str(exc)[:2000])
                    pause_yandex_recipient(connection, retry_at, next_step)
                    logger.warning("Yandex recipient rate limit: lead_id=%s pause_minutes=%s retry_at=%s",
                                   lead_id, delay, retry_at.isoformat())
                    return
                except YandexSenderRejected as exc:
                    logger.warning("Yandex sender refused: lead_id=%s sender=%s error=%s", lead_id, sender[0], exc)
                    if attempt == len(senders):
                        raise
                    index = (index + 1) % len(senders)
                    sent_count = 0
                    continue

                sent_count += 1
                next_index = index
                next_count = sent_count
                if sent_count == YANDEX_ROTATION_BATCH_SIZE:
                    next_index = (index + 1) % len(senders)
                    next_count = 0
                complete_yandex_email(connection, lead_id, next_index, next_count, from_email)
                break
    except YandexDeliveryUncertain as exc:
        logger.error("Yandex delivery uncertain: lead_id=%s sender=%s error=%s", lead_id, sender[0], exc)
        return
    except OSError as exc:
        _record_email_failure(lead_id, attempts, exc, previous_status="uncertain")
        return

    logger.info("Lead email sent: lead_id=%s sender=%s block_count=%s", lead_id, sender[0], sent_count)
    if next_index != index:
        logger.info("Yandex rotation: completed block sender=%s next_sender=%s", sender[0], senders[next_index][0])


def _record_email_failure(lead_id, attempts, exc, *, previous_status="processing") -> None:
    is_final = attempts + 1 >= EMAIL_MAX_ATTEMPTS
    mark_email_failed(lead_id, str(exc), final=is_final, previous_status=previous_status)
    logger.error(
        "Lead email failed: lead_id=%s attempt=%s/%s final=%s error=%s",
        lead_id,
        attempts + 1,
        EMAIL_MAX_ATTEMPTS,
        is_final,
        exc,
    )

