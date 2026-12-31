import os
import smtplib
import ssl
from datetime import datetime
from email.message import EmailMessage


def _send_email(recipient: str, subject: str, body: str) -> None:
    host = os.environ["SMTP_HOST"]
    port = int(os.environ["SMTP_PORT"])
    username = os.environ["SMTP_USERNAME"]
    password = os.environ["SMTP_PASSWORD"]
    sender = os.environ["SMTP_FROM_EMAIL"]

    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = sender
    message["To"] = recipient
    message.set_content(body)

    if port == 465:
        with smtplib.SMTP_SSL(
            host,
            port,
            context=ssl.create_default_context(),
            timeout=10,
        ) as smtp:
            smtp.login(username, password)
            smtp.send_message(message)
        return

    with smtplib.SMTP(host, port, timeout=10) as smtp:
        smtp.starttls(context=ssl.create_default_context())
        smtp.login(username, password)
        smtp.send_message(message)


def send_verification_code(recipient: str, code: str) -> None:
    _send_email(
        recipient,
        "Your Expense Manager verification code",
        f"Your Expense Manager verification code is {code}. "
        "It expires in 10 minutes. If you did not request this, ignore this email.",
    )


def send_email_changed_notice(recipient: str, new_email: str) -> None:
    _send_email(
        recipient,
        "Your Expense Manager email was changed",
        "The email address on your Expense Manager account was changed to "
        f"{new_email}. If you did not make this change, contact support immediately.",
    )


def send_budget_alert(
    recipient: str,
    threshold: int,
    period: str,
    current_spend: float,
    budget: float,
) -> None:
    month = datetime.strptime(period, "%Y-%m").strftime("%B %Y")
    _send_email(
        recipient,
        f"Your {month} budget reached {threshold}%",
        (
            f"Your spending for {month} has reached {threshold}% of your monthly budget.\n\n"
            f"Current spending: ₹{current_spend:,.2f}\n"
            f"Monthly budget: ₹{budget:,.2f}\n"
        ),
    )
