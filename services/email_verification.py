import hashlib
import hmac
import os
import re
import secrets
import smtplib
from threading import Lock
from datetime import datetime, timedelta, timezone

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from services.email_sender import send_verification_code
from utils.db import get_db

CODE_LIFETIME = timedelta(minutes=10)
RESEND_COOLDOWN = timedelta(seconds=60)
CODE_REQUEST_WINDOW = timedelta(minutes=15)
RATE_LIMIT_WINDOW = timedelta(hours=1)
MAX_CODE_REQUESTS_PER_EMAIL = 4
MAX_CODE_REQUESTS_PER_IP = 20
MAX_VERIFICATION_ATTEMPTS = 5
MAX_VERIFICATION_ATTEMPTS_PER_IP = 40
_index_lock = Lock()
_indexed_database = None


class VerificationUnavailable(Exception):
    pass


class VerificationIpRateLimited(Exception):
    pass


class VerificationCodeInvalid(Exception):
    pass


class VerificationDeliveryFailed(Exception):
    pass


def _database():
    global _indexed_database
    database = get_db()
    if database is None:
        raise VerificationUnavailable
    if database is not _indexed_database:
        with _index_lock:
            if database is not _indexed_database:
                database["auth_rate_limits"].create_index(
                    [("last_seen_at", 1)],
                    expireAfterSeconds=86400,
                    name="auth_rate_limit_cleanup",
                )
                database["email_verification_codes"].create_index(
                    [("expires_at", 1)],
                    expireAfterSeconds=0,
                    name="email_verification_expiry",
                )
                database["signup_credentials"].create_index(
                    [("expires_at", 1)],
                    expireAfterSeconds=0,
                    name="signup_credential_expiry",
                )
                _indexed_database = database
    return database


def _otp_hash(email: str, code: str) -> str:
    secret = os.environ["OTP_HASH_SECRET"].encode("utf-8")
    payload = f"{email}:{code}".encode("utf-8")
    return hmac.new(secret, payload, hashlib.sha256).hexdigest()


def _rate_limit_key(scope: str, identity: str) -> str:
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    return f"{scope}:{digest}"


def _consume_rate_limit(
    database,
    scope: str,
    identity: str,
    maximum: int,
    window: timedelta,
    now: datetime,
) -> bool:
    limits = database["auth_rate_limits"]
    update_pipeline = [
        {
            "$set": {
                "timestamps": {
                    "$filter": {
                        "input": {"$ifNull": ["$timestamps", []]},
                        "as": "timestamp",
                        "cond": {"$gt": ["$$timestamp", now - window]},
                    }
                }
            }
        },
        {
            "$set": {
                "request_accepted": {
                    "$lt": [{"$size": "$timestamps"}, maximum]
                },
                "timestamps": {
                    "$cond": [
                        {"$lt": [{"$size": "$timestamps"}, maximum]},
                        {"$concatArrays": ["$timestamps", [now]]},
                        "$timestamps",
                    ]
                },
                "last_seen_at": now,
            }
        },
    ]
    try:
        result = limits.find_one_and_update(
            {"_id": _rate_limit_key(scope, identity)},
            update_pipeline,
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
    except DuplicateKeyError:
        result = limits.find_one_and_update(
            {"_id": _rate_limit_key(scope, identity)},
            update_pipeline,
            return_document=ReturnDocument.AFTER,
        )
    return result["request_accepted"]


def request_verification_code(
    email: str,
    client_ip: str,
    purpose: str = "signup",
    user_id: str | None = None,
) -> None:
    database = _database()
    now = datetime.now(timezone.utc)
    if not _consume_rate_limit(
        database,
        "request-ip",
        client_ip,
        MAX_CODE_REQUESTS_PER_IP,
        RATE_LIMIT_WINDOW,
        now,
    ):
        raise VerificationIpRateLimited

    email = email.strip().lower()
    users = database[os.getenv("COLLECTION_USERS", "users")]
    existing_user = users.find_one({
        "$or": [
            {"email_normalized": email},
            {"email": {"$regex": f"^{re.escape(email)}$", "$options": "i"}},
        ]
    })
    if existing_user:
        return

    if not _consume_rate_limit(
        database,
        "request-email",
        email,
        MAX_CODE_REQUESTS_PER_EMAIL,
        CODE_REQUEST_WINDOW,
        now,
    ):
        return

    code = f"{secrets.randbelow(1_000_000):06d}"
    code_hash = _otp_hash(email, code)
    code_collection = database["email_verification_codes"]
    try:
        reserved = code_collection.find_one_and_update(
            {
                "_id": email,
                "$or": [
                    {"sent_at": {"$lte": now - RESEND_COOLDOWN}},
                    {"sent_at": {"$exists": False}},
                ],
            },
            {
                "$set": {
                    "email_normalized": email,
                    "code_hash": code_hash,
                    "expires_at": now + CODE_LIFETIME,
                    "sent_at": now,
                    "attempts": 0,
                    "purpose": purpose,
                    "user_id": user_id,
                }
            },
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
    except DuplicateKeyError:
        return

    if reserved is None:
        return

    try:
        send_verification_code(email, code)
    except (OSError, smtplib.SMTPException) as error:
        raise VerificationDeliveryFailed from error


def verify_verification_code(
    email: str,
    code: str,
    client_ip: str,
    purpose: str = "signup",
    user_id: str | None = None,
) -> str:
    database = _database()
    now = datetime.now(timezone.utc)
    if not _consume_rate_limit(
        database,
        "verify-ip",
        client_ip,
        MAX_VERIFICATION_ATTEMPTS_PER_IP,
        RATE_LIMIT_WINDOW,
        now,
    ):
        raise VerificationIpRateLimited

    email = email.strip().lower()
    codes = database["email_verification_codes"]
    record = codes.find_one_and_update(
        {
            "_id": email,
            "expires_at": {"$gt": now},
            "attempts": {"$lt": MAX_VERIFICATION_ATTEMPTS},
            "purpose": purpose,
            "user_id": user_id,
        },
        {"$inc": {"attempts": 1}},
        return_document=ReturnDocument.AFTER,
    )
    if record is None or not hmac.compare_digest(
        record["code_hash"],
        _otp_hash(email, code),
    ):
        raise VerificationCodeInvalid

    if codes.delete_one({
        "_id": email,
        "code_hash": record["code_hash"],
        "expires_at": {"$gt": now},
    }).deleted_count != 1:
        raise VerificationCodeInvalid

    credential_id = secrets.token_urlsafe(32)
    credential_expiry = now + timedelta(minutes=15)
    credential_hash = hmac.new(
        os.environ["OTP_HASH_SECRET"].encode("utf-8"),
        credential_id.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    credentials = database["signup_credentials"]
    credentials.insert_one({
        "_id": credential_hash,
        "email_normalized": email,
        "expires_at": credential_expiry,
        "consumed": False,
        "purpose": purpose,
        "user_id": user_id,
    })
    return credential_id


def consume_signup_credential(
    email: str,
    credential_id: str,
    purpose: str = "signup",
    user_id: str | None = None,
) -> bool:
    database = _database()
    credential_hash = hmac.new(
        os.environ["OTP_HASH_SECRET"].encode("utf-8"),
        credential_id.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    credential = database["signup_credentials"].find_one_and_update(
        {
            "_id": credential_hash,
            "email_normalized": email.strip().lower(),
            "expires_at": {"$gt": datetime.now(timezone.utc)},
            "consumed": False,
            "purpose": purpose,
            "user_id": user_id,
        },
        {"$set": {"consumed": True, "consumed_at": datetime.now(timezone.utc)}},
        return_document=ReturnDocument.AFTER,
    )
    return credential is not None
