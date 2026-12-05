from __future__ import annotations

import json
import smtplib
import ssl
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from typing import Any
from urllib.parse import parse_qs, urlsplit

from app.config import (
    CITY_LEADS,
    EMAIL_TIMEZONE_LABEL,
    MAIL_PROVIDER,
    SMTP_PORT,
    SMTP_SERVER,
    SMTP_TIMEOUT_SECONDS,
    TO_EMAIL,
    UNIS_FROM_EMAIL,
    UNIS_SMTP_HOST,
    UNIS_SMTP_PASSWORD,
    UNIS_SMTP_PORT,
    UNIS_SMTP_USERNAME,
    UNIS_TO_EMAIL,
    YANDEX_APP_PASSWORD,
    YANDEX_BACKUP_1_APP_PASSWORD,
    YANDEX_BACKUP_1_EMAIL,
    YANDEX_BACKUP_2_APP_PASSWORD,
    YANDEX_BACKUP_2_EMAIL,
    YANDEX_EMAIL,
)


class YandexSenderRejected(smtplib.SMTPException):
    pass


class YandexDeliveryUncertain(smtplib.SMTPException):
    pass


class YandexRecipientRateLimited(smtplib.SMTPException):
    pass


def get_yandex_rotation_senders() -> tuple[tuple[str, str], ...]:
    if MAIL_PROVIDER != "yandex":
        return ()
    backups = (
        (YANDEX_BACKUP_1_EMAIL, YANDEX_BACKUP_1_APP_PASSWORD),
        (YANDEX_BACKUP_2_EMAIL, YANDEX_BACKUP_2_APP_PASSWORD),
    )
    if not any(email or password for email, password in backups):
        return ()
    senders = ((YANDEX_EMAIL, YANDEX_APP_PASSWORD), *backups)
    if not all(email and password for email, password in senders):
        raise RuntimeError("Yandex rotation needs three addresses and three app passwords")
    if len({email.lower() for email, _ in senders}) != len(senders):
        raise RuntimeError("Yandex rotation needs three distinct addresses")
    return senders


def send_lead_email(lead: dict[str, Any], *, yandex_sender: tuple[str, str] | None = None) -> str:
    if yandex_sender is None:
        from_email, smtp_login, smtp_password, to_email = _get_mail_provider_settings()
    else:
        from_email, smtp_password = yandex_sender
        smtp_login = from_email
        to_email = _required_value(TO_EMAIL, "TO_EMAIL")

    payload = lead.get("payload") or {}
    if not isinstance(payload, dict):
        payload = {"raw_payload": str(payload)}

    message = EmailMessage()
    message["From"] = from_email
    message["To"] = to_email
    message["Subject"] = _build_subject(payload)
    if MAIL_PROVIDER == "unisender":
        message["X-UNISENDER-GO"] = json.dumps({"track_links": 0}, ensure_ascii=True)
    message.set_content(_build_message_body(payload=payload, received_at=lead.get("received_at")))

    if yandex_sender is not None:
        _send_rotating_yandex(message, smtp_login, smtp_password)
        return from_email

    if MAIL_PROVIDER == "yandex":
        with smtplib.SMTP_SSL(SMTP_SERVER, SMTP_PORT, timeout=SMTP_TIMEOUT_SECONDS) as smtp:
            smtp.login(smtp_login, smtp_password)
            smtp.send_message(message)
        return from_email

    with smtplib.SMTP(UNIS_SMTP_HOST, UNIS_SMTP_PORT, timeout=SMTP_TIMEOUT_SECONDS) as smtp:
        smtp.ehlo()
        smtp.starttls()
        smtp.ehlo()
        smtp.login(smtp_login, smtp_password)
        smtp.send_message(message)
    return from_email


def _send_rotating_yandex(message: EmailMessage, login: str, password: str) -> None:
    smtp = smtplib.SMTP_SSL(
        SMTP_SERVER, SMTP_PORT, timeout=SMTP_TIMEOUT_SECONDS, context=ssl.create_default_context()
    )
    try:
        try:
            smtp.login(login, password)
        except smtplib.SMTPAuthenticationError as exc:
            raise YandexSenderRejected(str(exc)) from exc

        try:
            smtp.send_message(message)
        except smtplib.SMTPSenderRefused as exc:
            raise YandexSenderRejected(str(exc)) from exc
        except smtplib.SMTPDataError as exc:
            if b"recipient" in exc.smtp_error.lower():
                if exc.smtp_code == 450:
                    raise YandexRecipientRateLimited(str(exc)) from exc
                raise
            raise YandexSenderRejected(str(exc)) from exc
        except smtplib.SMTPRecipientsRefused as exc:
            if any(code == 450 for code, _ in exc.recipients.values()):
                raise YandexRecipientRateLimited(str(exc)) from exc
            raise
        except OSError as exc:
            raise YandexDeliveryUncertain(f"Connection interrupted during send: {type(exc).__name__}") from exc
    finally:
        # A broken QUIT after accepting DATA must not trigger a retry.
        with suppress(OSError):
            smtp.close()


def _get_mail_provider_settings() -> tuple[str, str, str, str]:
    if MAIL_PROVIDER == "yandex":
        from_email = _required_value(YANDEX_EMAIL, "YANDEX_EMAIL")
        app_password = _required_value(YANDEX_APP_PASSWORD, "YANDEX_APP_PASSWORD")
        to_email = _required_value(TO_EMAIL, "TO_EMAIL")
        return from_email, from_email, app_password, to_email

    if MAIL_PROVIDER == "unisender":
        smtp_username = _required_value(UNIS_SMTP_USERNAME, "UNIS_SMTP_USERNAME")
        smtp_password = _required_value(UNIS_SMTP_PASSWORD, "UNIS_SMTP_PASSWORD")
        from_email = _required_value(UNIS_FROM_EMAIL, "UNIS_FROM_EMAIL")
        to_email = _required_value(UNIS_TO_EMAIL, "UNIS_TO_EMAIL")
        return from_email, smtp_username, smtp_password, to_email

    raise RuntimeError("MAIL_PROVIDER must be either 'yandex' or 'unisender'")


def _required_value(value: str, env_name: str) -> str:
    if not value:
        raise RuntimeError(f"{env_name} is not set")
    return value


def _build_subject(payload: dict[str, Any]) -> str:
    lead_marker = _first_non_empty(payload.get("vid"), payload.get("uuid"))
    return f"Новая идентификация Гость #{lead_marker}"


def _build_message_body(payload: dict[str, Any], received_at: Any) -> str:
    identification_time = _format_identification_time(payload, received_at)
    lead_marker = _first_non_empty(payload.get("vid"), payload.get("uuid"))
    name = f"Гость #{lead_marker}"
    city = _as_text(CITY_LEADS)
    phone = _extract_first_phone(payload)
    page_url = _as_text(payload.get("page"))

    utm_source = _get_utm_value(payload, "utm_source")
    utm_medium = _get_utm_value(payload, "utm_medium")
    utm_campaign = _get_utm_value(payload, "utm_campaign")
    utm_content = _get_utm_value(payload, "utm_content")
    utm_term = _get_utm_value(payload, "utm_term")
    yclid = _get_utm_value(payload, "yclid")

    lines = [
        f"Время идентификации: {identification_time}",
        f"Имя: {name}",
        f"Город: {city}",
        f"Часовой пояс: {EMAIL_TIMEZONE_LABEL}",
        f"Телефон: {phone}",
        "URL:",
        f"1) {page_url}",
        "",
        f"utm_source: {utm_source}",
        f"utm_medium: {utm_medium}",
        f"utm_campaign: {utm_campaign}",
        f"utm_content: {utm_content}",
        f"utm_term: {utm_term}",
        f"yclid: {yclid}",
    ]
    return "\n".join(lines)


def _format_identification_time(payload: dict[str, Any], received_at: Any) -> str:
    source_time = payload.get("time")
    if source_time is not None:
        try:
            parsed = datetime.fromtimestamp(int(str(source_time)), tz=timezone.utc)
            return parsed.astimezone(timezone(timedelta(hours=3))).replace(tzinfo=None).isoformat(sep=" ")
        except (TypeError, ValueError, OverflowError):
            pass

    if isinstance(received_at, datetime):
        return received_at.replace(tzinfo=None).isoformat(sep=" ")

    return datetime.now().isoformat(sep=" ")


def _extract_first_phone(payload: dict[str, Any]) -> str:
    phones = payload.get("phones")
    if isinstance(phones, list) and phones:
        return _as_text(phones[0])
    return ""


def _get_utm_value(payload: dict[str, Any], key: str) -> str:
    utm_payload = payload.get("utm")
    if isinstance(utm_payload, dict):
        value = utm_payload.get(key)
        if value not in (None, ""):
            return _as_text(value)

    page_url = _as_text(payload.get("page"))
    if page_url:
        parsed_qs = parse_qs(urlsplit(page_url).query)
        values = parsed_qs.get(key) or []
        if values:
            return _as_text(values[0])

    return ""


def _first_non_empty(*values: Any) -> str:
    for value in values:
        text = _as_text(value)
        if text:
            return text
    return ""


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()

