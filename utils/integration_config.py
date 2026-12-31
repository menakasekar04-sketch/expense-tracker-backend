import os
from urllib.parse import urlparse


def _is_enabled(name: str, environ: dict[str, str]) -> bool:
    value = environ.get(name, "false").strip().lower()
    if value not in {"true", "false", "1", "0", "yes", "no"}:
        raise RuntimeError(f"{name} must be true or false")
    return value in {"true", "1", "yes"}


def validate_integration_config(environ: dict[str, str] | None = None) -> None:
    """Validate credentials only for integrations explicitly enabled for rollout."""
    settings = os.environ if environ is None else environ
    email_verification = _is_enabled("EMAIL_VERIFICATION_ENABLED", settings)
    budget_alerts = _is_enabled("BUDGET_EMAIL_ALERTS_ENABLED", settings)
    google_oauth = _is_enabled("GOOGLE_OAUTH_ENABLED", settings)
    github_oauth = _is_enabled("GITHUB_OAUTH_ENABLED", settings)

    required: list[str] = []
    if email_verification or budget_alerts:
        required.extend([
            "SMTP_HOST",
            "SMTP_PORT",
            "SMTP_USERNAME",
            "SMTP_PASSWORD",
            "SMTP_FROM_EMAIL",
        ])
    if email_verification:
        required.extend(["OTP_HASH_SECRET", "FRONTEND_URL"])
    if google_oauth:
        required.extend([
            "GOOGLE_CLIENT_ID",
            "GOOGLE_CLIENT_SECRET",
            "GOOGLE_REDIRECT_URI",
            "FRONTEND_URL",
        ])
    if github_oauth:
        required.extend([
            "GITHUB_CLIENT_ID",
            "GITHUB_CLIENT_SECRET",
            "GITHUB_REDIRECT_URI",
            "FRONTEND_URL",
        ])
        github_app_type = settings.get("GITHUB_APP_TYPE", "oauth_app").strip().lower()
        if github_app_type not in {"oauth_app", "github_app"}:
            raise RuntimeError("GITHUB_APP_TYPE must be oauth_app or github_app")

    missing = sorted({name for name in required if not settings.get(name, "").strip()})
    if missing:
        raise RuntimeError(
            "Enabled integrations are missing configuration: " + ", ".join(missing)
        )

    if email_verification or budget_alerts:
        host = settings["SMTP_HOST"].strip()
        parsed_host = urlparse(f"//{host}")
        try:
            host_port = parsed_host.port
        except ValueError as error:
            raise RuntimeError(
                "SMTP_HOST must be a hostname such as smtp.gmail.com, without a URL scheme or port"
            ) from error
        if (
            not parsed_host.hostname
            or host_port is not None
            or parsed_host.path
            or parsed_host.query
            or parsed_host.fragment
            or "://" in host
        ):
            raise RuntimeError(
                "SMTP_HOST must be a hostname such as smtp.gmail.com, without a URL scheme or port"
            )
        try:
            port = int(settings["SMTP_PORT"])
        except ValueError as error:
            raise RuntimeError("SMTP_PORT must be an integer between 1 and 65535") from error
        if not 1 <= port <= 65535:
            raise RuntimeError("SMTP_PORT must be an integer between 1 and 65535")
        if host.lower() == "smtp.gmail.com" and port not in {465, 587}:
            raise RuntimeError("Gmail SMTP_PORT must be 465 (SSL) or 587 (STARTTLS)")
        if "@" not in settings["SMTP_FROM_EMAIL"]:
            raise RuntimeError("SMTP_FROM_EMAIL must be a valid sender email address")
    if email_verification and len(settings["OTP_HASH_SECRET"]) < 32:
        raise RuntimeError("OTP_HASH_SECRET must contain at least 32 characters")

    for name in ("FRONTEND_URL", "GOOGLE_REDIRECT_URI", "GITHUB_REDIRECT_URI"):
        if name in required:
            parsed = urlparse(settings[name])
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise RuntimeError(f"{name} must be an absolute HTTP(S) URL")
