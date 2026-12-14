
import os
import smtplib
import logging
from pathlib import Path
from email.message import EmailMessage
from dotenv import load_dotenv

logger = logging.getLogger(__name__)

# Always load the latest credentials from this project's .env
ENV_FILE = Path(__file__).with_name(".env")
load_dotenv(ENV_FILE, override=True)


def send_email(to_email, subject, body):

    # Read credentials when sending, not just at import time
    sender_email = os.getenv("EMAIL", "").strip()
    app_password = os.getenv("APP_PASSWORD", "").replace(" ", "")

    if not sender_email or not app_password:
        logger.error("Email configuration is missing.")
        return False

    try:
        message = EmailMessage()
        message["Subject"] = subject
        message["From"] = sender_email
        message["To"] = to_email
        message.set_content(body)

        with smtplib.SMTP_SSL(
            "smtp.gmail.com",
            465,
            timeout=30
        ) as server:

            server.login(sender_email, app_password)
            server.send_message(message)

        logger.info("Email sent successfully.")
        return True

    except Exception:
        logger.exception("Email sending failed")
        return False
