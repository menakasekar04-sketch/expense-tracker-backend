import base64
import hashlib
import logging
import os
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from threading import Lock
from urllib.parse import urlencode

import httpx
from jose import JWTError, jwt
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from utils.db import (
    get_collection_users,
    get_db,
    get_user_by_email,
    get_user_by_id,
    get_user_by_provider_identity,
    get_user_id_by_username,
    insert_user,
    normalize_email,
)

OAUTH_STATE_LIFETIME = timedelta(minutes=10)
OAUTH_EXCHANGE_LIFETIME = timedelta(minutes=1)
_index_lock = Lock()
_indexed_database = None
logger = logging.getLogger(__name__)


class OAuthFlowError(Exception):
    def __init__(self, code: str, mode: str = "login"):
        super().__init__(code)
        self.code = code
        self.mode = mode


class OAuthStorageError(Exception):
    pass


def _safe_provider_error_code(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return "unknown"
    error_code = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(error_code, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", error_code):
        return error_code
    return "unknown"


def _safe_github_api_error_code(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return "unknown"
    message = payload.get("message") if isinstance(payload, dict) else None
    if not isinstance(message, str):
        return "unknown"

    normalized_message = message.lower()
    if normalized_message == "bad credentials":
        return "bad_credentials"
    if "resource not accessible by integration" in normalized_message:
        return "insufficient_permissions"
    if "api rate limit exceeded" in normalized_message:
        return "rate_limited"
    if "requires authentication" in normalized_message:
        return "authentication_required"
    return "unknown"


def _jwt_claim_failure_reason(error: JWTError) -> str:
    message = str(error).lower()
    if "at_hash" in message or "access_token" in message:
        return "invalid_access_token_hash"
    if "audience" in message:
        return "invalid_audience"
    if "invalid claim format" in message:
        return "invalid_audience_format"
    if "issuer" in message:
        return "invalid_issuer"
    if "expired" in message:
        return "expired_token"
    if "issued at" in message and "integer" in message:
        return "invalid_issued_at"
    if "expiration time claim" in message:
        return "invalid_expiration"
    if "not before claim" in message:
        return "invalid_not_before"
    if "not yet valid" in message:
        return "token_not_yet_valid"
    if "subject" in message:
        return "invalid_subject"
    if "jwt id" in message:
        return "invalid_jwt_id"
    if "missing required key" in message:
        return "missing_required_claim"
    return "claims_invalid"


def _raise_provider_request_error(
    provider: str,
    stage: str,
    error: httpx.HTTPError,
) -> None:
    status_code = (
        error.response.status_code
        if isinstance(error, httpx.HTTPStatusError)
        else None
    )
    if status_code is None:
        logger.warning(
            "OAuth provider request failed: provider=%s stage=%s error=%s",
            provider,
            stage,
            type(error).__name__,
        )
        raise OAuthFlowError("provider_unavailable") from error

    provider_error = _safe_provider_error_code(error.response)
    if provider == "github" and stage in {"user_lookup", "email_lookup"}:
        provider_error = _safe_github_api_error_code(error.response)
        app_type = os.getenv("GITHUB_APP_TYPE", "oauth_app").strip().lower()
        if app_type == "github_app":
            scope_detail = " permission_model=github_app"
        else:
            required_scope = {
                "user_lookup": "read:user",
                "email_lookup": "user:email",
            }[stage]
            granted_scopes_header = error.response.headers.get("X-OAuth-Scopes")
            if granted_scopes_header is None:
                scope_status = "unknown"
            else:
                granted_scopes = {
                    scope.strip()
                    for scope in granted_scopes_header.split(",")
                    if scope.strip()
                }
                scope_status = (
                    "granted" if required_scope in granted_scopes else "missing"
                )
            scope_detail = f" required_scope_status={scope_status}"
    else:
        scope_detail = ""
    logger.warning(
        "OAuth provider request failed: provider=%s stage=%s status=%s provider_error=%s%s",
        provider,
        stage,
        status_code,
        provider_error,
        scope_detail,
    )
    if 400 <= status_code < 500 and status_code != 429:
        raise OAuthFlowError("provider_rejected") from error
    raise OAuthFlowError("provider_unavailable") from error


@dataclass(frozen=True)
class OAuthIdentity:
    provider: str
    subject: str
    email: str
    display_name: str
    username: str


def _database():
    global _indexed_database
    database = get_db()
    if database is None:
        raise OAuthStorageError
    if database is not _indexed_database:
        with _index_lock:
            if database is not _indexed_database:
                database["oauth_states"].create_index(
                    [("expires_at", 1)],
                    expireAfterSeconds=0,
                    name="oauth_state_expiry",
                )
                database["oauth_exchanges"].create_index(
                    [("expires_at", 1)],
                    expireAfterSeconds=0,
                    name="oauth_exchange_expiry",
                )
                _indexed_database = database
    return database


def _provider_config(provider: str) -> tuple[str, str, str]:
    if provider == "google":
        prefix = "GOOGLE"
    elif provider == "github":
        prefix = "GITHUB"
    else:
        raise OAuthFlowError("unsupported_provider")

    enabled = os.getenv(f"{prefix}_OAUTH_ENABLED", "false").strip().lower()
    if enabled not in {"true", "1", "yes"}:
        raise OAuthFlowError("provider_disabled")
    client_id = os.getenv(f"{prefix}_CLIENT_ID", "")
    client_secret = os.getenv(f"{prefix}_CLIENT_SECRET", "")
    redirect_uri = os.getenv(f"{prefix}_REDIRECT_URI", "")
    if not client_id or not client_secret or not redirect_uri:
        raise OAuthFlowError("provider_misconfigured")
    return client_id, client_secret, redirect_uri


def create_authorization_url(provider: str, mode: str, user_id: str | None = None) -> str:
    client_id, _, redirect_uri = _provider_config(provider)
    if mode not in {"login", "link"} or (mode == "link" and not user_id):
        raise OAuthFlowError("invalid_flow")

    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32) if provider == "google" else None
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode("ascii")).digest()
    ).rstrip(b"=").decode("ascii")
    now = datetime.now(timezone.utc)
    _database()["oauth_states"].insert_one({
        "_id": hashlib.sha256(state.encode("ascii")).hexdigest(),
        "provider": provider,
        "mode": mode,
        "user_id": user_id,
        "code_verifier": verifier,
        "nonce": nonce,
        "redirect_uri": redirect_uri,
        "expires_at": now + OAUTH_STATE_LIFETIME,
        "consumed": False,
    })

    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    if provider == "google":
        params.update({
            "response_type": "code",
            "scope": "openid email profile",
            "prompt": "select_account",
            "nonce": nonce,
        })
        endpoint = "https://accounts.google.com/o/oauth2/v2/auth"
    else:
        app_type = os.getenv("GITHUB_APP_TYPE", "oauth_app").strip().lower()
        if app_type == "oauth_app":
            params["scope"] = "read:user user:email"
        elif app_type != "github_app":
            raise OAuthFlowError("provider_misconfigured")
        endpoint = "https://github.com/login/oauth/authorize"
    return f"{endpoint}?{urlencode(params)}"


def consume_oauth_state(provider: str, state: str) -> dict | None:
    state_hash = hashlib.sha256(state.encode("utf-8")).hexdigest()
    now = datetime.now(timezone.utc)
    return _database()["oauth_states"].find_one_and_update(
        {
            "_id": state_hash,
            "provider": provider,
            "expires_at": {"$gt": now},
            "consumed": False,
        },
        {"$set": {"consumed": True, "consumed_at": now}},
        return_document=ReturnDocument.AFTER,
    )


def _exchange_code(provider: str, code: str, verifier: str, redirect_uri: str) -> dict:
    client_id, client_secret, _ = _provider_config(provider)
    token_url = (
        "https://oauth2.googleapis.com/token"
        if provider == "google"
        else "https://github.com/login/oauth/access_token"
    )
    headers = {"Accept": "application/json"}
    form = {
        "client_id": client_id,
        "client_secret": client_secret,
        "code": code,
        "redirect_uri": redirect_uri,
        "code_verifier": verifier,
    }
    if provider == "google":
        form["grant_type"] = "authorization_code"
    try:
        with httpx.Client(timeout=10) as client:
            response = client.post(token_url, data=form, headers=headers)
            response.raise_for_status()
            payload = response.json()
    except httpx.HTTPError as error:
        _raise_provider_request_error(provider, "token_exchange", error)
    except ValueError as error:
        logger.warning(
            "OAuth provider returned an invalid token response: provider=%s",
            provider,
        )
        raise OAuthFlowError("provider_rejected") from error
    if not isinstance(payload, dict) or payload.get("error"):
        logger.warning(
            "OAuth provider rejected token exchange: provider=%s error=%s",
            provider,
            payload.get("error", "invalid_response")
            if isinstance(payload, dict)
            else "invalid_response",
        )
        raise OAuthFlowError("provider_rejected")
    return payload


def _google_identity(token_data: dict, expected_nonce: str) -> OAuthIdentity:
    id_token = token_data.get("id_token")
    if not isinstance(id_token, str):
        logger.warning("Google token response did not contain an ID token")
        raise OAuthFlowError("provider_rejected")
    access_token = token_data.get("access_token")
    client_id, _, _ = _provider_config("google")
    try:
        with httpx.Client(timeout=10) as client:
            response = client.get("https://www.googleapis.com/oauth2/v3/certs")
            response.raise_for_status()
        jwks = response.json()
        if not isinstance(jwks, dict) or not isinstance(jwks.get("keys"), list):
            logger.warning("Google returned an invalid signing-key response")
            raise OAuthFlowError("provider_rejected")
        keys = jwks["keys"]
        token_header = jwt.get_unverified_header(id_token)
        signing_key = next(
            key for key in keys
            if isinstance(key, dict)
            if key.get("kid") == token_header.get("kid")
        )
        claims = jwt.decode(
            id_token,
            signing_key,
            algorithms=["RS256"],
            audience=client_id,
            issuer=["https://accounts.google.com", "accounts.google.com"],
            access_token=access_token,
        )
    except OAuthFlowError:
        raise
    except httpx.HTTPError as error:
        _raise_provider_request_error("google", "signing_key_lookup", error)
    except JWTError as error:
        logger.warning(
            "Google ID token validation failed: error=%s reason=%s",
            type(error).__name__,
            _jwt_claim_failure_reason(error),
        )
        raise OAuthFlowError("provider_rejected") from error
    except (ValueError, KeyError, StopIteration) as error:
        logger.warning(
            "Google ID token validation failed: error=%s reason=invalid_token_structure",
            type(error).__name__,
        )
        raise OAuthFlowError("provider_rejected") from error

    email = claims.get("email")
    subject = claims.get("sub")
    if not isinstance(email, str) or claims.get("email_verified") is not True:
        logger.warning("Google ID token did not provide a verified email")
        raise OAuthFlowError("unverified_provider_email")
    if not isinstance(subject, str) or not subject:
        logger.warning("Google ID token did not provide a subject")
        raise OAuthFlowError("provider_rejected")
    if claims.get("nonce") != expected_nonce:
        logger.warning("Google ID token nonce did not match the OAuth request")
        raise OAuthFlowError("unverified_provider_email")
    return OAuthIdentity(
        provider="google",
        subject=subject,
        email=normalize_email(email),
        display_name=claims.get("name") if isinstance(claims.get("name"), str) else "",
        username=email.split("@", 1)[0],
    )


def _github_identity(token_data: dict) -> OAuthIdentity:
    access_token = token_data.get("access_token")
    if not isinstance(access_token, str):
        raise OAuthFlowError("provider_rejected")
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    try:
        with httpx.Client(timeout=10, headers=headers) as client:
            user_response = client.get("https://api.github.com/user")
            try:
                user_response.raise_for_status()
            except httpx.HTTPError as error:
                _raise_provider_request_error("github", "user_lookup", error)
            user_data = user_response.json()
            emails_response = client.get("https://api.github.com/user/emails")
            try:
                emails_response.raise_for_status()
            except httpx.HTTPError as error:
                _raise_provider_request_error("github", "email_lookup", error)
            emails = emails_response.json()
    except httpx.HTTPError as error:
        _raise_provider_request_error("github", "identity_lookup", error)
    except ValueError as error:
        logger.warning("GitHub returned an invalid identity response")
        raise OAuthFlowError("provider_rejected") from error

    if not isinstance(user_data, dict) or not isinstance(emails, list):
        raise OAuthFlowError("provider_rejected")
    primary_email = next(
        (
            item.get("email")
            for item in emails
            if isinstance(item, dict)
            and item.get("primary") is True
            and item.get("verified") is True
            and isinstance(item.get("email"), str)
        ),
        None,
    )
    subject = user_data.get("id")
    login = user_data.get("login")
    if primary_email is None or subject is None or not isinstance(login, str) or not login:
        raise OAuthFlowError("unverified_provider_email")
    display_name = user_data.get("name")
    return OAuthIdentity(
        provider="github",
        subject=str(subject),
        email=normalize_email(primary_email),
        display_name=display_name if isinstance(display_name, str) else login,
        username=login,
    )


def fetch_oauth_identity(provider: str, code: str, state_record: dict) -> OAuthIdentity:
    token_data = _exchange_code(
        provider,
        code,
        state_record["code_verifier"],
        state_record["redirect_uri"],
    )
    if provider == "google":
        nonce = state_record.get("nonce")
        if not isinstance(nonce, str):
            raise OAuthFlowError("invalid_state")
        return _google_identity(token_data, nonce)
    return _github_identity(token_data)


def _account_identity(identity: OAuthIdentity) -> dict:
    return {
        "provider": identity.provider,
        "provider_subject": identity.subject,
        "linked_at": datetime.now(timezone.utc),
    }


def _username_base(value: str) -> str:
    username = re.sub(r"[^a-zA-Z0-9._-]", "-", value).strip("._-")
    return (username or "user")[:32]


def find_or_create_oauth_user(identity: OAuthIdentity) -> dict:
    if get_collection_users() is None:
        raise OAuthStorageError
    existing_identity_user = get_user_by_provider_identity(
        identity.provider,
        identity.subject,
    )
    if existing_identity_user:
        return existing_identity_user

    if get_user_by_email(identity.email):
        raise OAuthFlowError("account_link_required")

    username_base = _username_base(identity.username)
    for attempt in range(5):
        username = (
            username_base
            if attempt == 0
            else f"{username_base[:26]}-{secrets.token_hex(3)}"
        )
        if get_user_id_by_username(username):
            continue

        created_at = datetime.now(timezone.utc)
        user = {
            "username": username,
            "email": identity.email,
            "email_normalized": identity.email,
            "email_verified": True,
            "email_verified_at": created_at,
            "auth_identities": [_account_identity(identity)],
            "budget_email_enabled": False,
            "full_name": identity.display_name or None,
            "created_at": created_at,
            "updated_at": created_at,
            "expenses_id": [],
            "budget": 0.0,
            "total_spent": 0.0,
            "transactions_id": [],
        }
        try:
            inserted = insert_user(user)
        except DuplicateKeyError:
            inserted = False
        if inserted:
            created_user = get_user_by_email(identity.email)
            if created_user is not None:
                return created_user
            raise OAuthStorageError
        if get_user_by_email(identity.email):
            raise OAuthFlowError("account_link_required")
    raise OAuthFlowError("account_creation_failed")


def link_oauth_identity(user_id: str, identity: OAuthIdentity) -> None:
    collection = get_collection_users()
    user = get_user_by_id(user_id)
    if collection is None or user is None:
        raise OAuthStorageError

    owner = get_user_by_provider_identity(identity.provider, identity.subject)
    if owner and str(owner["_id"]) != str(user["_id"]):
        raise OAuthFlowError("provider_identity_in_use", "link")
    if any(
        connected.get("provider") == identity.provider
        for connected in user.get("auth_identities", [])
    ):
        raise OAuthFlowError("provider_already_linked", "link")

    try:
        result = collection.update_one(
            {
                "_id": user["_id"],
                "auth_identities.provider": {"$ne": identity.provider},
            },
            {
                "$push": {"auth_identities": _account_identity(identity)},
                "$set": {"updated_at": datetime.now(timezone.utc)},
            },
        )
    except DuplicateKeyError as error:
        raise OAuthFlowError("provider_identity_in_use", "link") from error
    if result.modified_count != 1:
        raise OAuthFlowError("provider_already_linked", "link")


def create_oauth_exchange_code(user_id: str) -> str:
    code = secrets.token_urlsafe(32)
    code_hash = hashlib.sha256(code.encode("ascii")).hexdigest()
    _database()["oauth_exchanges"].insert_one({
        "_id": code_hash,
        "user_id": user_id,
        "expires_at": datetime.now(timezone.utc) + OAUTH_EXCHANGE_LIFETIME,
        "consumed": False,
    })
    return code


def consume_oauth_exchange_code(code: str) -> str | None:
    code_hash = hashlib.sha256(code.encode("utf-8")).hexdigest()
    exchange = _database()["oauth_exchanges"].find_one_and_update(
        {
            "_id": code_hash,
            "expires_at": {"$gt": datetime.now(timezone.utc)},
            "consumed": False,
        },
        {"$set": {"consumed": True, "consumed_at": datetime.now(timezone.utc)}},
        return_document=ReturnDocument.AFTER,
    )
    return exchange.get("user_id") if exchange else None
