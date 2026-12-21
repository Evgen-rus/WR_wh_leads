import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

import requests
import yaml
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from app.config import CITY_LEADS, EMAIL_TIMEZONE_LABEL
from app.database import EXCLUSION_REASON, UNASSIGNED_REASON, delivery_excluded, engine, leadgost, provider_leads
from app.services.mailer import _build_message_body, _extract_first_phone, _get_utm_value

ROUTES = Path(__file__).resolve().parents[2] / "domains.yaml"
CHANNELS = {"moscow", "dubai", "thailand", "homeliga"}
DELAYS = (1, 5, 15, 60, 180)
LOG = logging.getLogger("leadgost")


def read_routes():
    content = ROUTES.read_text(encoding="utf-8-sig")
    config = yaml.safe_load(content)
    if not isinstance(config, list) or not config:
        raise ValueError("Expected a list of routing blocks")
    routes = []
    for block in config:
        if not isinstance(block, dict) or set(block) not in (
            {"priority", "channel", "contains"}, {"priority", "channel", "equals"}
        ):
            raise ValueError("Invalid routing block")
        priority, channel = block["priority"], block["channel"]
        if type(priority) is not int or priority < 1 or channel not in CHANNELS:
            raise ValueError("Invalid priority or channel")
        exact = "equals" in block
        patterns = block["equals" if exact else "contains"]
        if not isinstance(patterns, list) or not patterns:
            raise ValueError("Expected routing patterns")
        for pattern in patterns:
            if not isinstance(pattern, str) or not pattern.strip():
                raise ValueError("Invalid routing pattern")
            routes.append((priority, channel, exact, pattern.strip()))
    return sorted(routes, reverse=True)


def channel_for(row, routes):
    try:
        page = urlsplit(str(row.payload.get("page") or "")).hostname
        site = str(row.site or "").strip()
        host = urlsplit(site if "://" in site else "//" + site).hostname
        body = _build_message_body(row.payload, row.received_at)
    except ValueError:
        return None
    if not page or (site and (not host or host.rstrip(".") != page.rstrip("."))):
        return None
    winner = None
    best = None
    for priority, channel, exact, pattern in routes:
        if best is not None and priority < best:
            break
        matches = body == pattern if exact else pattern in body
        if matches:
            if winner and winner != channel:
                return None
            best, winner = priority, channel
    return winner


def enqueue(start, routes):
    leads = provider_leads.c
    query = (
        select(leads.id, leads.site, leads.payload, leads.received_at)
        .outerjoin(leadgost, leadgost.c.lead_id == leads.id)
        .where(leads.received_at >= start, leadgost.c.lead_id.is_(None))
        .order_by(leads.id).limit(100)
    )
    with engine.begin() as conn:
        items = []
        for row in conn.execute(query):
            if delivery_excluded(row.site, row.payload.get("page")):
                items.append(dict(lead_id=row.id, channel=None, status="excluded", error=EXCLUSION_REASON))
                continue
            channel = channel_for(row, routes)
            items.append(dict(lead_id=row.id, channel=channel, status="pending" if channel else "unassigned",
                              error=None if channel else UNASSIGNED_REASON))
        if items:
            conn.execute(insert(leadgost).on_conflict_do_nothing(), items)


def make_body(row):
    payload = row.payload
    page = str(payload.get("page") or "").strip()
    phone = re.sub(r"[\s()-]", "", _extract_first_phone(payload))
    if not re.fullmatch(r"\+?[0-9]+", phone) or urlsplit(page).scheme not in ("https", "http"):
        raise ValueError("Invalid phone or page")
    identified = row.received_at
    if payload.get("time") is not None:
        identified = datetime.fromtimestamp(int(str(payload["time"])), tz=timezone.utc)
    msk = identified.astimezone(timezone(timedelta(hours=3)))
    body = {
        "id": row.lead_uid or f"wr-{row.id}",
        "identified_at": msk.isoformat(timespec="seconds"),
        "guest_id": str(payload.get("vid") or payload.get("uuid") or ""),
        "phone": phone, "pages": [page], "city": CITY_LEADS,
        "timezone": EMAIL_TIMEZONE_LABEL.replace(" ", ""),
        "ym_uid": payload.get("ym_uid"),
    }
    for key in ("utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term", "yclid"):
        body[key] = _get_utm_value(payload, key)
    return {key: value for key, value in body.items() if value}


def send(row, key):
    try:
        body = make_body(row)
    except (ValueError, TypeError, OverflowError, OSError):
        return "failed", "Invalid payload"
    try:
        response = requests.post(
            f"https://amo-integra2.estateliga.work/leads/leadgost/{row.channel}",
            headers={"X-Lead-Key": key}, json=body, timeout=(5, 12), allow_redirects=False,
        )
    except requests.RequestException as exc:
        return "retry", type(exc).__name__
    code = response.status_code
    if code in (200, 202):
        try:
            result = response.json()
        except ValueError:
            result = None
        if isinstance(result, dict) and result.get("status") == {200: "duplicate", 202: "accepted"}[code]:
            return "sent", None
        return "retry", "Unexpected response"
    return ("retry" if code >= 500 or code in (408, 429) else "failed"), f"HTTP {code}"


def deliver_one(key):
    leads, queue = provider_leads.c, leadgost.c
    query = (
        select(leads.id, leads.lead_uid, leads.payload, leads.received_at, queue.channel, queue.attempts)
        .join(leadgost, queue.lead_id == leads.id)
        .where(
            leads.email_status == "sent", leads.email_sent_at.is_not(None),
            queue.status.in_(("pending", "retry")),
            queue.next_at.is_(None) | (queue.next_at <= func.now()),
        )
        .order_by(queue.updated_at, leads.id).limit(1)
        .with_for_update(of=leadgost, skip_locked=True)
    )
    # Lock only the API job. A crash before commit reuses the same id.
    with engine.begin() as conn:
        row = conn.execute(query).first()
        if row is None:
            return False
        status, error = send(row, key)
        now = datetime.now(timezone.utc)
        next_at = None
        if status == "retry":
            if row.attempts < len(DELAYS):
                next_at = now + timedelta(minutes=DELAYS[row.attempts])
            else:
                status = "failed"
        conn.execute(leadgost.update().where(queue.lead_id == row.id).values(
            status=status, attempts=row.attempts + 1, next_at=next_at, updated_at=now, error=error,
        ))
        LOG.info("lead=%s channel=%s status=%s error=%s", row.id, row.channel, status, error)
        return True


def main():
    if os.getenv("LEADGOST_ENABLED", "").lower() != "true":
        return
    key = os.environ["LEADGOST_API_KEY"].strip()
    start = datetime.fromisoformat(os.environ["LEADGOST_START_AT"])
    if not key or start.tzinfo is None:
        raise ValueError("Missing key or timezone")
    while True:
        enqueue(start, read_routes())
        for _ in range(100):
            if not deliver_one(key):
                time.sleep(5)
                break


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()
