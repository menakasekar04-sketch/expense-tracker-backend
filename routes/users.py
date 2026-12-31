import logging
import os
import smtplib
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Depends, Request, status
from fastapi.responses import RedirectResponse
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict, EmailStr, Field
from passlib.context import CryptContext
from jose import JWTError, jwt
from pymongo.errors import PyMongoError
from pymongo.errors import DuplicateKeyError
from services.oauth import (
    OAuthFlowError,
    OAuthStorageError,
    consume_oauth_exchange_code,
    consume_oauth_state,
    create_authorization_url,
    create_oauth_exchange_code,
    fetch_oauth_identity,
    find_or_create_oauth_user,
    link_oauth_identity,
)
from services.email_verification import (
    VerificationCodeInvalid,
    VerificationDeliveryFailed,
    VerificationIpRateLimited,
    VerificationUnavailable,
    consume_signup_credential,
    request_verification_code,
    verify_verification_code,
)
from services.email_sender import send_email_changed_notice
from utils.db import (
    insert_user,
    get_user_by_email,
    get_user_by_id,
    get_collection_users,
    delete_user,
    get_user_id_by_username,
    normalize_email,
)

# Router setup
router = APIRouter(prefix="/users", tags=["users"])
security = HTTPBearer()

# Security setup
pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
SECRET_KEY = os.getenv("SECRET_KEY", "your-secret-key-change-in-production")
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 30
logger = logging.getLogger(__name__)


# Pydantic models
class UserCreate(BaseModel):
    username: str
    email: EmailStr
    password: str
    signup_credential: str
    full_name: Optional[str] = None
    budget: float = 0.0


class EmailVerificationRequest(BaseModel):
    email: EmailStr


class EmailVerificationCheck(BaseModel):
    email: EmailStr
    code: str = Field(pattern=r"^\d{6}$")


class SignupCredentialResponse(BaseModel):
    signup_credential: str


class OAuthExchangeRequest(BaseModel):
    code: str


class OAuthAuthorizationResponse(BaseModel):
    authorization_url: str


class UserProfileUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: str = Field(min_length=1, max_length=32)
    full_name: Optional[str] = Field(default=None, max_length=100)


class EmailChangeRequest(BaseModel):
    email: EmailStr


class EmailChangeCodeCheck(BaseModel):
    email: EmailStr
    code: str = Field(pattern=r"^\d{6}$")


class EmailChangeApply(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: EmailStr
    email_change_credential: str


class EmailChangeCredentialResponse(BaseModel):
    email_change_credential: str


class BudgetEmailPreferences(BaseModel):
    enabled: bool


class UserPasswordUpdate(BaseModel):
    current_password: Optional[str] = None
    new_password: str = Field(min_length=8, max_length=128)


class UserLogin(BaseModel):
    email: EmailStr
    password: str


class UserResponse(BaseModel):
    id: str
    username: str
    email: str
    full_name: Optional[str] = None
    budget: float
    total_spent: float
    created_at: datetime
    email_verified: bool = False
    email_verified_at: Optional[datetime] = None
    connected_providers: list[str] = Field(default_factory=list)
    budget_email_enabled: bool = False
    has_password: bool = False


class Token(BaseModel):
    access_token: str
    token_type: str
    user: UserResponse


class TokenData(BaseModel):
    subject: Optional[str] = None

# Utility functions


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verify a password against its hash."""
    return pwd_context.verify(plain_password, hashed_password)


def get_password_hash(password: str) -> str:
    """Hash a password."""
    return pwd_context.hash(password)


def create_access_token(data: dict, expires_delta: Optional[timedelta] = None):
    """Create a JWT access token."""
    to_encode = data.copy()
    if expires_delta:
        expire = datetime.utcnow() + expires_delta
    else:
        expire = datetime.utcnow() + timedelta(minutes=15)
    to_encode.update({"exp": expire})
    encoded_jwt = jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)
    return encoded_jwt


def authenticate_user(email: str, password: str):
    """Authenticate a user by email and password."""
    user = get_user_by_email(email)
    if not user or not user.get("password"):
        return False
    if not verify_password(password, user["password"]):
        return False
    return user


async def get_current_user(credentials: HTTPAuthorizationCredentials = Depends(security)):
    """Get the current user from JWT token."""
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )

    try:
        payload = jwt.decode(credentials.credentials,
                             SECRET_KEY, algorithms=[ALGORITHM])
        subject = payload.get("sub")
        if not isinstance(subject, str) or not subject:
            raise credentials_exception
        token_data = TokenData(subject=subject)
    except JWTError:
        raise credentials_exception

    subject = token_data.subject
    if len(subject) == 24 and all(character in "0123456789abcdefABCDEF" for character in subject):
        user = get_user_by_id(subject)
    else:
        # Existing access tokens use email subjects and remain valid until expiry.
        user = get_user_by_email(subject)
    if user is None:
        raise credentials_exception
    return user


def convert_user_to_response(user_doc: dict) -> UserResponse:
    """Convert MongoDB user document to UserResponse model."""
    return UserResponse(
        id=str(user_doc["_id"]),
        username=user_doc["username"],
        email=user_doc["email"],
        full_name=user_doc.get("full_name"),
        budget=user_doc.get("budget", 0.0),
        total_spent=user_doc.get("total_spent", 0.0),
        created_at=user_doc["created_at"],
        email_verified=user_doc.get("email_verified", False),
        email_verified_at=user_doc.get("email_verified_at"),
        connected_providers=sorted({
            identity.get("provider")
            for identity in (user_doc.get("auth_identities") or [])
            if isinstance(identity, dict)
            and isinstance(identity.get("provider"), str)
        }),
        budget_email_enabled=user_doc.get("budget_email_enabled", False),
        has_password=bool(user_doc.get("password")),
    )

# Routes


@router.post("/verification/request", status_code=status.HTTP_202_ACCEPTED)
def request_email_verification_code(
    verification_request: EmailVerificationRequest,
    request: Request,
):
    """Request a time-limited signup verification code."""
    if os.getenv("EMAIL_VERIFICATION_ENABLED", "false").strip().lower() not in {
        "true", "1", "yes"
    }:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Email verification is not enabled on this server",
        )

    client_ip = request.client.host if request.client else "unknown"
    try:
        request_verification_code(
            normalize_email(str(verification_request.email)),
            client_ip,
        )
    except VerificationIpRateLimited:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many verification requests. Please try again later.",
        )
    except VerificationDeliveryFailed as error:
        logger.error(
            "Verification email delivery failed: %s",
            type(error.__cause__).__name__ if error.__cause__ else "SMTPError",
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="We could not deliver the code. Please wait a minute and try again.",
        )
    except VerificationUnavailable:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Verification service is temporarily unavailable",
        )
    except PyMongoError as error:
        logger.error("Verification storage failed: %s", type(error).__name__)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Verification service is temporarily unavailable",
        )

    return {
        "message": "If this address can be used, a verification code will be sent."
    }


@router.post(
    "/verification/verify",
    response_model=SignupCredentialResponse,
)
def verify_email_verification_code(
    verification: EmailVerificationCheck,
    request: Request,
):
    """Verify a one-time email code and issue a single-use signup credential."""
    if os.getenv("EMAIL_VERIFICATION_ENABLED", "false").strip().lower() not in {
        "true", "1", "yes"
    }:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Email verification is not enabled on this server",
        )

    email = normalize_email(str(verification.email))
    client_ip = request.client.host if request.client else "unknown"
    try:
        credential_id = verify_verification_code(
            email,
            verification.code,
            client_ip,
        )
    except VerificationIpRateLimited:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many verification attempts. Please try again later.",
        )
    except VerificationCodeInvalid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The code is invalid or expired. Request a new code and try again.",
        )
    except VerificationUnavailable:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Verification service is temporarily unavailable",
        )
    except PyMongoError as error:
        logger.error("Verification storage failed: %s", type(error).__name__)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Verification service is temporarily unavailable",
        )

    signup_credential = create_access_token(
        data={
            "sub": email,
            "purpose": "signup",
            "jti": credential_id,
        },
        expires_delta=timedelta(minutes=15),
    )
    return SignupCredentialResponse(signup_credential=signup_credential)


def _oauth_frontend_redirect(path: str, **params: str) -> RedirectResponse:
    frontend_url = os.getenv("FRONTEND_URL", "http://localhost:3000").rstrip("/")
    return RedirectResponse(
        f"{frontend_url}/{path.lstrip('/')}?{urlencode(params)}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.get("/oauth/{provider}/start")
def start_oauth_login(provider: str):
    try:
        authorization_url = create_authorization_url(provider, "login")
    except OAuthFlowError as error:
        return _oauth_frontend_redirect("login", oauth_error=error.code)
    except (OAuthStorageError, PyMongoError) as error:
        logger.error("OAuth state storage failed: %s", type(error).__name__)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Sign-in is temporarily unavailable",
        )
    return RedirectResponse(authorization_url, status_code=status.HTTP_302_FOUND)


@router.get(
    "/oauth/{provider}/link",
    response_model=OAuthAuthorizationResponse,
)
def start_oauth_link(
    provider: str,
    current_user: dict = Depends(get_current_user),
):
    try:
        authorization_url = create_authorization_url(
            provider,
            "link",
            str(current_user["_id"]),
        )
    except OAuthFlowError as error:
        return _oauth_frontend_redirect(
            "profile",
            oauth_error=error.code,
        )
    except (OAuthStorageError, PyMongoError) as error:
        logger.error("OAuth state storage failed: %s", type(error).__name__)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Provider linking is temporarily unavailable",
        )
    return OAuthAuthorizationResponse(authorization_url=authorization_url)


@router.get("/oauth/{provider}/callback")
def oauth_callback(
    provider: str,
    code: Optional[str] = None,
    state: Optional[str] = None,
    error: Optional[str] = None,
):
    if not state:
        return _oauth_frontend_redirect("login", oauth_error="invalid_state")
    try:
        state_record = consume_oauth_state(provider, state)
    except (OAuthStorageError, PyMongoError) as storage_error:
        logger.error("OAuth state storage failed: %s", type(storage_error).__name__)
        return _oauth_frontend_redirect("login", oauth_error="service_unavailable")
    if state_record is None:
        return _oauth_frontend_redirect("login", oauth_error="invalid_state")

    mode = state_record.get("mode")
    return_path = "profile" if mode == "link" else "login"
    if error or not code:
        return _oauth_frontend_redirect(return_path, oauth_error="provider_denied")

    try:
        identity = fetch_oauth_identity(provider, code, state_record)
        if mode == "link":
            user_id = state_record.get("user_id")
            if not isinstance(user_id, str):
                raise OAuthFlowError("invalid_state", "link")
            link_oauth_identity(user_id, identity)
            return _oauth_frontend_redirect(
                "profile",
                oauth_linked=provider,
            )
        if mode != "login":
            raise OAuthFlowError("invalid_state")
        user = find_or_create_oauth_user(identity)
        exchange_code = create_oauth_exchange_code(str(user["_id"]))
        return _oauth_frontend_redirect(
            "oauth/callback",
            code=exchange_code,
        )
    except OAuthFlowError as flow_error:
        return _oauth_frontend_redirect(
            return_path,
            oauth_error=flow_error.code,
        )
    except (OAuthStorageError, PyMongoError) as storage_error:
        logger.error("OAuth account storage failed: %s", type(storage_error).__name__)
        return _oauth_frontend_redirect(
            return_path,
            oauth_error="service_unavailable",
        )


@router.post("/oauth/exchange", response_model=Token)
def exchange_oauth_login_code(exchange_request: OAuthExchangeRequest):
    try:
        user_id = consume_oauth_exchange_code(exchange_request.code)
    except (OAuthStorageError, PyMongoError) as error:
        logger.error("OAuth exchange storage failed: %s", type(error).__name__)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Sign-in is temporarily unavailable",
        )
    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="OAuth sign-in has expired or was already used",
        )
    user = get_user_by_id(user_id)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="OAuth account is no longer available",
        )
    access_token = create_access_token(
        data={"sub": str(user["_id"])},
        expires_delta=timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES),
    )
    return Token(
        access_token=access_token,
        token_type="bearer",
        user=convert_user_to_response(user),
    )


@router.delete("/oauth/{provider}", response_model=UserResponse)
def unlink_oauth_provider(
    provider: str,
    current_user: dict = Depends(get_current_user),
):
    if provider not in {"google", "github"}:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Unsupported sign-in provider",
        )
    identities = current_user.get("auth_identities", [])
    if not any(identity.get("provider") == provider for identity in identities):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Provider is not linked to this account",
        )
    if not current_user.get("password") and len(identities) <= 1:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Add another sign-in method before unlinking this provider",
        )

    collection = get_collection_users()
    if collection is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Account storage is temporarily unavailable",
        )
    unlink_filter = {
        "_id": current_user["_id"],
        "auth_identities.provider": provider,
    }
    if not current_user.get("password"):
        unlink_filter["auth_identities.1"] = {"$exists": True}
    result = collection.update_one(
        unlink_filter,
        {
            "$pull": {"auth_identities": {"provider": provider}},
            "$set": {"updated_at": datetime.now(timezone.utc)},
        },
    )
    if result.matched_count != 1:
        raise HTTPException(
            status_code=(
                status.HTTP_409_CONFLICT
                if not current_user.get("password")
                else status.HTTP_404_NOT_FOUND
            ),
            detail=(
                "Add another sign-in method before unlinking this provider"
                if not current_user.get("password")
                else "Account was not found"
            ),
        )
    updated_user = get_user_by_id(str(current_user["_id"]))
    if updated_user is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to retrieve updated account",
        )
    return convert_user_to_response(updated_user)


@router.post("/register", response_model=Token, status_code=status.HTTP_201_CREATED)
async def register_user(user: UserCreate):
    """Register a new user."""
    email = normalize_email(str(user.email))
    try:
        credential_payload = jwt.decode(
            user.signup_credential,
            SECRET_KEY,
            algorithms=[ALGORITHM],
        )
    except JWTError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Email verification is required to create an account",
        )
    credential_id = credential_payload.get("jti")
    if (
        credential_payload.get("purpose") != "signup"
        or credential_payload.get("sub") != email
        or not isinstance(credential_id, str)
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Email verification is required to create an account",
        )

    # Check if user already exists
    existing_user = get_user_by_email(email)
    if existing_user:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Email already registered"
        )

    # Check if username already exists
    existing_username = get_user_id_by_username(user.username)
    if existing_username:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Username already taken"
        )

    try:
        credential_consumed = consume_signup_credential(email, credential_id)
    except VerificationUnavailable:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Verification service is temporarily unavailable",
        )
    except PyMongoError as error:
        logger.error("Signup credential storage failed: %s", type(error).__name__)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Verification service is temporarily unavailable",
        )
    if not credential_consumed:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Email verification is invalid, expired, or already used",
        )

    # Create user document
    hashed_password = get_password_hash(user.password)
    verified_at = datetime.utcnow()
    user_doc = {
        "username": user.username,
        "email": email,
        "email_normalized": email,
        "email_verified": True,
        "email_verified_at": verified_at,
        "auth_identities": [],
        "budget_email_enabled": False,
        "full_name": user.full_name,
        "password": hashed_password,
        "created_at": verified_at,
        "updated_at": verified_at,
        "expenses_id": [],
        "budget": user.budget,
        "total_spent": 0.0,
        "transactions_id": []
    }

    # Insert user into database
    if not insert_user(user_doc):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Email or username is already registered",
        )

    # Get the created user to return with token
    created_user = get_user_by_email(email)
    if not created_user:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to retrieve created user"
        )

    # Create access token
    access_token_expires = timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    access_token = create_access_token(
        data={"sub": str(created_user["_id"])}, expires_delta=access_token_expires
    )

    return Token(
        access_token=access_token,
        token_type="bearer",
        user=convert_user_to_response(created_user)
    )


@router.post("/login", response_model=Token)
async def login_user(user_credentials: UserLogin):
    """Login a user and return JWT token."""
    user = authenticate_user(user_credentials.email, user_credentials.password)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )

    access_token_expires = timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    access_token = create_access_token(
        data={"sub": str(user["_id"])}, expires_delta=access_token_expires
    )

    return Token(
        access_token=access_token,
        token_type="bearer",
        user=convert_user_to_response(user)
    )


@router.get("/me", response_model=UserResponse)
async def get_current_user_info(current_user: dict = Depends(get_current_user)):
    """Get current user information."""
    return convert_user_to_response(current_user)


@router.patch("/me/profile", response_model=UserResponse)
async def update_user_profile(
    profile_data: UserProfileUpdate,
    current_user: dict = Depends(get_current_user),
):
    username = profile_data.username.strip()
    if not username:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Username cannot be empty",
        )
    existing_username_id = get_user_id_by_username(username)
    if existing_username_id and existing_username_id != str(current_user["_id"]):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Username is already taken",
        )

    collection = get_collection_users()
    if collection is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Account storage is temporarily unavailable",
        )
    update_fields = {
        "username": username,
        "updated_at": datetime.now(timezone.utc),
    }
    if "full_name" in profile_data.model_fields_set:
        update_fields["full_name"] = (
            profile_data.full_name.strip() or None
            if profile_data.full_name
            else None
        )
    try:
        update_result = collection.update_one(
            {"_id": current_user["_id"]},
            {"$set": update_fields},
        )
    except DuplicateKeyError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Username is already taken",
        )
    if update_result.matched_count != 1:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Account was not found",
        )
    updated_user = get_user_by_id(str(current_user["_id"]))
    if updated_user is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to retrieve updated profile",
        )
    return convert_user_to_response(updated_user)


@router.post("/me/email/verification/request", status_code=status.HTTP_202_ACCEPTED)
def request_email_change_code(
    email_request: EmailChangeRequest,
    request: Request,
    current_user: dict = Depends(get_current_user),
):
    if os.getenv("EMAIL_VERIFICATION_ENABLED", "false").strip().lower() not in {
        "true", "1", "yes"
    }:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Email verification is not enabled on this server",
        )
    new_email = normalize_email(str(email_request.email))
    current_email = normalize_email(current_user["email"])
    if new_email == current_email:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Enter an email address different from your current one",
        )
    if get_user_by_email(new_email):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This email address is already associated with an account",
        )

    client_ip = request.client.host if request.client else "unknown"
    try:
        request_verification_code(
            new_email,
            client_ip,
            purpose="email_change",
            user_id=str(current_user["_id"]),
        )
    except VerificationIpRateLimited:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many verification requests. Please try again later.",
        )
    except VerificationDeliveryFailed as error:
        logger.error(
            "Email-change code delivery failed: %s",
            type(error.__cause__).__name__ if error.__cause__ else "SMTPError",
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="We could not deliver the code. Please wait a minute and try again.",
        )
    except VerificationUnavailable:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Verification service is temporarily unavailable",
        )
    except PyMongoError as error:
        logger.error("Email-change verification storage failed: %s", type(error).__name__)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Verification service is temporarily unavailable",
        )
    return {"message": "If this address is available, a verification code will be sent."}


@router.post(
    "/me/email/verification/verify",
    response_model=EmailChangeCredentialResponse,
)
def verify_email_change_code(
    verification: EmailChangeCodeCheck,
    request: Request,
    current_user: dict = Depends(get_current_user),
):
    if os.getenv("EMAIL_VERIFICATION_ENABLED", "false").strip().lower() not in {
        "true", "1", "yes"
    }:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Email verification is not enabled on this server",
        )
    email = normalize_email(str(verification.email))
    client_ip = request.client.host if request.client else "unknown"
    user_id = str(current_user["_id"])
    try:
        credential_id = verify_verification_code(
            email,
            verification.code,
            client_ip,
            purpose="email_change",
            user_id=user_id,
        )
    except VerificationIpRateLimited:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many verification attempts. Please try again later.",
        )
    except VerificationCodeInvalid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The code is invalid or expired. Request a new code and try again.",
        )
    except VerificationUnavailable:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Verification service is temporarily unavailable",
        )
    except PyMongoError as error:
        logger.error("Email-change verification storage failed: %s", type(error).__name__)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Verification service is temporarily unavailable",
        )

    credential = create_access_token(
        data={
            "sub": user_id,
            "email": email,
            "old_email": normalize_email(current_user["email"]),
            "purpose": "email_change",
            "jti": credential_id,
        },
        expires_delta=timedelta(minutes=15),
    )
    return EmailChangeCredentialResponse(email_change_credential=credential)


@router.put("/me/email", response_model=UserResponse)
def change_user_email(
    change: EmailChangeApply,
    current_user: dict = Depends(get_current_user),
):
    new_email = normalize_email(str(change.email))
    try:
        payload = jwt.decode(
            change.email_change_credential,
            SECRET_KEY,
            algorithms=[ALGORITHM],
        )
    except JWTError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Email verification is required to change this address",
        )
    credential_id = payload.get("jti")
    user_id = str(current_user["_id"])
    if (
        payload.get("purpose") != "email_change"
        or payload.get("sub") != user_id
        or payload.get("email") != new_email
        or payload.get("old_email") != normalize_email(current_user["email"])
        or not isinstance(credential_id, str)
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Email verification is required to change this address",
        )
    if get_user_by_email(new_email):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This email address is already associated with an account",
        )
    try:
        credential_consumed = consume_signup_credential(
            new_email,
            credential_id,
            purpose="email_change",
            user_id=user_id,
        )
    except (VerificationUnavailable, PyMongoError) as error:
        logger.error("Email-change credential storage failed: %s", type(error).__name__)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Verification service is temporarily unavailable",
        )
    if not credential_consumed:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Email verification is invalid, expired, or already used",
        )

    collection = get_collection_users()
    if collection is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Account storage is temporarily unavailable",
        )
    old_email = current_user["email"]
    old_email_was_verified = current_user.get("email_verified", False)
    changed_at = datetime.now(timezone.utc)
    try:
        update_result = collection.update_one(
            {
                "_id": current_user["_id"],
                "email_normalized": normalize_email(old_email),
            },
            {
                "$set": {
                    "email": new_email,
                    "email_normalized": new_email,
                    "email_verified": True,
                    "email_verified_at": changed_at,
                    "updated_at": changed_at,
                }
            },
        )
    except DuplicateKeyError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This email address is already associated with an account",
        )
    if update_result.matched_count != 1:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Account details changed during verification; request a new code",
        )

    if old_email_was_verified:
        try:
            send_email_changed_notice(old_email, new_email)
        except (OSError, smtplib.SMTPException) as error:
            logger.error("Prior-email change notice failed: %s", type(error).__name__)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Email was changed, but the prior address could not be notified. Contact support.",
            )

    updated_user = get_user_by_id(user_id)
    if updated_user is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to retrieve updated account",
        )
    return convert_user_to_response(updated_user)


@router.put("/me/notification-preferences", response_model=UserResponse)
def update_budget_email_preferences(
    preferences: BudgetEmailPreferences,
    current_user: dict = Depends(get_current_user),
):
    if preferences.enabled and not current_user.get("email_verified", False):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Verify your email address before enabling budget alerts",
        )
    collection = get_collection_users()
    if collection is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Account storage is temporarily unavailable",
        )
    collection.update_one(
        {"_id": current_user["_id"]},
        {
            "$set": {
                "budget_email_enabled": preferences.enabled,
                "updated_at": datetime.now(timezone.utc),
            }
        },
    )
    updated_user = get_user_by_id(str(current_user["_id"]))
    if updated_user is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to retrieve updated account",
        )
    return convert_user_to_response(updated_user)


@router.put("/me/password", response_model=UserResponse)
def update_user_password(
    password_data: UserPasswordUpdate,
    current_user: dict = Depends(get_current_user),
):
    if current_user.get("password"):
        if (
            not password_data.current_password
            or not verify_password(
                password_data.current_password,
                current_user["password"],
            )
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Current password is incorrect",
            )
    collection = get_collection_users()
    if collection is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Account storage is temporarily unavailable",
        )
    result = collection.update_one(
        {"_id": current_user["_id"]},
        {
            "$set": {
                "password": get_password_hash(password_data.new_password),
                "updated_at": datetime.now(timezone.utc),
            }
        },
    )
    if result.matched_count != 1:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Account was not found",
        )
    updated_user = get_user_by_id(str(current_user["_id"]))
    if updated_user is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to retrieve updated account",
        )
    return convert_user_to_response(updated_user)


@router.delete("/me", status_code=status.HTTP_204_NO_CONTENT)
async def delete_current_user(current_user: dict = Depends(get_current_user)):
    """Delete the current user account."""
    user_id = str(current_user["_id"])

    if not delete_user(user_id):
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to delete user"
        )

    return {"message": "User deleted successfully"}


@router.put("/budget", response_model=UserResponse)
async def update_user_budget(
    budget_data: dict,
    current_user: dict = Depends(get_current_user)
):
    """Update user's budget."""
    from utils.db import update_budget
    from services.budget_notifications import (
        capture_monthly_spend,
        evaluate_budget_thresholds,
    )

    new_budget = budget_data.get("budget")
    if new_budget is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Budget value is required"
        )

    if not isinstance(new_budget, (int, float)) or new_budget < 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Budget must be a positive number"
        )

    user_id = str(current_user["_id"])
    current_period = datetime.utcnow()
    previous_spend = capture_monthly_spend(user_id, current_period)
    if not update_budget(user_id, float(new_budget)):
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to update budget"
        )

    # Get updated user data
    updated_user = get_user_by_id(user_id)
    if not updated_user:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to retrieve updated user data"
        )

    evaluate_budget_thresholds(
        user_id,
        current_period,
        previous_spend,
        previous_budget=float(current_user.get("budget", 0) or 0),
    )
    return convert_user_to_response(updated_user)
    password: str
