import asyncio
import logging
import os
import smtplib
from datetime import date, datetime, timedelta, timezone

from bson import ObjectId
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError, PyMongoError

from services.email_sender import send_budget_alert
from utils.db import get_collection_expense, get_collection_users, get_db

logger = logging.getLogger(__name__)
THRESHOLDS = (0.5, 0.75, 1.0)
MAX_DELIVERY_ATTEMPTS = 8
LEASE_DURATION = timedelta(minutes=2)


def month_bounds(period: date | datetime) -> tuple[datetime, datetime]:
    if isinstance(period, datetime):
        if period.tzinfo is not None:
            period = period.astimezone(timezone.utc).replace(tzinfo=None)
        period_date = period.date()
    else:
        period_date = period
    start = datetime(period_date.year, period_date.month, 1)
    if period_date.month == 12:
        end = datetime(period_date.year + 1, 1, 1)
    else:
        end = datetime(period_date.year, period_date.month + 1, 1)
    return start, end


def monthly_spend(user_id: str, period: date | datetime) -> float:
    expenses = get_collection_expense()
    if expenses is None:
        raise RuntimeError("Expense storage is unavailable")
    start, end = month_bounds(period)
    totals = list(expenses.aggregate([
        {
            "$match": {
                "user_id": user_id,
                "created_at": {"$gte": start, "$lt": end},
            }
        },
        {"$group": {"_id": None, "total": {"$sum": "$amount"}}},
    ]))
    return float(totals[0]["total"]) if totals else 0.0


def capture_monthly_spend(user_id: str, period: date | datetime) -> float | None:
    if os.getenv("BUDGET_EMAIL_ALERTS_ENABLED", "false").strip().lower() not in {
        "true", "1", "yes",
    }:
        return None
    try:
        return monthly_spend(user_id, period)
    except (RuntimeError, PyMongoError):
        logger.exception("Could not capture monthly spend for budget notifications")
        return None


def evaluate_budget_thresholds(
    user_id: str,
    period: date | datetime,
    previous_spend: float | None,
    previous_budget: float | None = None,
) -> None:
    if os.getenv("BUDGET_EMAIL_ALERTS_ENABLED", "false").strip().lower() not in {
        "true", "1", "yes",
    } or previous_spend is None:
        return

    users = get_collection_users()
    database = get_db()
    expenses = get_collection_expense()
    if users is None or database is None or expenses is None:
        logger.error("Budget alert enqueue skipped because database storage is unavailable")
        return

    try:
        query_id = ObjectId(user_id) if len(user_id) == 24 else user_id
    except Exception:
        query_id = user_id
    user = users.find_one({"_id": query_id})
    if (
        user is None
        or not user.get("email_verified", False)
        or not user.get("budget_email_enabled", False)
    ):
        return

    budget = float(user.get("budget", 0) or 0)
    old_budget = float(previous_budget if previous_budget is not None else budget)
    if budget <= 0:
        return

    try:
        current_spend = monthly_spend(user_id, period)
    except (RuntimeError, PyMongoError):
        logger.exception("Could not calculate monthly spend for budget notifications")
        return

    period_start, _ = month_bounds(period)
    period_key = period_start.strftime("%Y-%m")
    outbox = database["budget_email_outbox"]
    for threshold in THRESHOLDS:
        previously_reached = old_budget > 0 and previous_spend >= old_budget * threshold
        if previously_reached or current_spend < budget * threshold:
            continue
        percentage = int(threshold * 100)
        key = f"{user_id}:{period_key}:{percentage}"
        message = {
            "idempotency_key": key,
            "user_id": user_id,
            "period": period_key,
            "threshold": percentage,
            "recipient": user["email"],
            "budget": budget,
            "current_spend": current_spend,
            "template_version": 1,
            "status": "pending",
            "attempts": 0,
            "next_attempt_at": datetime.now(timezone.utc).replace(tzinfo=None),
            "created_at": datetime.now(timezone.utc).replace(tzinfo=None),
            "lease_until": None,
            "last_error": None,
        }
        try:
            outbox.insert_one(message)
        except DuplicateKeyError:
            continue
        except PyMongoError:
            logger.exception(
                "Could not persist budget alert for user %s, month %s, threshold %s",
                user_id,
                period_key,
                percentage,
            )
        else:
            logger.info(
                "Budget alert queued: period=%s threshold=%s",
                period_key,
                percentage,
            )


def process_one_outbox_message(database=None) -> bool:
    database = database if database is not None else get_db()
    if database is None:
        raise RuntimeError("Budget alert storage is unavailable")
    outbox = database["budget_email_outbox"]
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    message = outbox.find_one_and_update(
        {
            "status": "pending",
            "next_attempt_at": {"$lte": now},
            "$or": [
                {"lease_until": None},
                {"lease_until": {"$lte": now}},
            ],
        },
        {
            "$set": {"lease_until": now + LEASE_DURATION},
            "$inc": {"attempts": 1},
        },
        sort=[("next_attempt_at", 1), ("created_at", 1)],
        return_document=ReturnDocument.AFTER,
    )
    if message is None:
        return False

    try:
        send_budget_alert(
            message["recipient"],
            message["threshold"],
            message["period"],
            message["current_spend"],
            message["budget"],
        )
    except (OSError, smtplib.SMTPException, ValueError) as error:
        attempts = int(message["attempts"])
        permanent = attempts >= MAX_DELIVERY_ATTEMPTS
        delay_seconds = min(3600, 30 * (2 ** min(attempts - 1, 7)))
        update = {
            "$set": {
                "status": "failed" if permanent else "pending",
                "next_attempt_at": now + timedelta(seconds=delay_seconds),
                "last_error": type(error).__name__,
            },
            "$unset": {"lease_until": ""},
        }
        outbox.update_one({"_id": message["_id"]}, update)
        logger.warning(
            "Budget alert delivery failed: period=%s threshold=%s attempt=%s/%s error=%s",
            message.get("period", "unknown"),
            message.get("threshold", "unknown"),
            attempts,
            MAX_DELIVERY_ATTEMPTS,
            type(error).__name__,
        )
        return True

    outbox.update_one(
        {"_id": message["_id"], "status": "pending"},
        {
            "$set": {
                "status": "sent",
                "sent_at": datetime.now(timezone.utc).replace(tzinfo=None),
                "last_error": None,
            },
            "$unset": {"lease_until": ""},
        },
    )
    logger.info(
        "Budget alert delivered: period=%s threshold=%s",
        message["period"],
        message["threshold"],
    )
    return True


async def run_budget_email_worker(stop_event: asyncio.Event, interval_seconds: float = 5) -> None:
    while not stop_event.is_set():
        try:
            processed = await asyncio.to_thread(process_one_outbox_message)
        except (RuntimeError, PyMongoError):
            logger.exception("Budget alert worker could not access outbox storage")
            processed = False
        if processed:
            continue
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval_seconds)
        except asyncio.TimeoutError:
            pass
