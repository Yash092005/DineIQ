
import os
import time
import requests

from config import SMTP_MAX_RETRIES, SMTP_TIMEOUT_SECONDS
from dotenv import load_dotenv

load_dotenv()


class GmailClient:
    """
    Backward-compatible email client.
    Uses Brevo Transactional Email API over HTTPS.
    """

    BREVO_API_URL = "https://api.brevo.com/v3/smtp/email"

    def __init__(self):
        self.brevo_api_key = os.getenv("BREVO_API_KEY")
        self.sender_email = os.getenv(
            "SENDER_EMAIL") or os.getenv("GMAIL_USER")
        self.sender_name = os.getenv("SENDER_NAME", "DineIQ")

    def send_email(self, to_email: str, subject: str, body: str):
        if not self.brevo_api_key:
            raise ValueError("BREVO_API_KEY not configured.")

        if not self.sender_email:
            raise ValueError("SENDER_EMAIL not configured.")

        if not to_email or not str(to_email).strip():
            raise ValueError("Recipient email is required.")

        payload = {
            "sender": {
                "name": self.sender_name,
                "email": self.sender_email,
            },
            "to": [{"email": str(to_email).strip()}],
            "subject": subject,
            "textContent": body,
        }

        headers = {
            "accept": "application/json",
            "api-key": self.brevo_api_key,
            "content-type": "application/json",
        }

        max_attempts = max(1, SMTP_MAX_RETRIES)

        for attempt in range(1, max_attempts + 1):
            try:
                response = requests.post(
                    self.BREVO_API_URL,
                    json=payload,
                    headers=headers,
                    timeout=SMTP_TIMEOUT_SECONDS,
                )

                if 200 <= response.status_code < 300:
                    print(f"Email accepted by Brevo for {to_email}")
                    if not response.content:
                        return None
                    try:
                        return response.json()
                    except ValueError:
                        return None

                if response.status_code in (400, 401, 403, 404, 422):
                    raise ValueError(
                        f"Brevo rejected email request "
                        f"({response.status_code}): {response.text}"
                    )

                if response.status_code == 429 or response.status_code >= 500:
                    raise requests.RequestException(
                        f"Transient Brevo API error "
                        f"({response.status_code}): {response.text}"
                    )

                raise RuntimeError(
                    f"Brevo API request failed "
                    f"({response.status_code}): {response.text}"
                )

            except (ValueError, RuntimeError):
                raise

            except (requests.Timeout, requests.ConnectionError,
                    requests.RequestException) as exc:
                if attempt < max_attempts:
                    print(
                        f"Transient Brevo error "
                        f"(attempt {attempt}/{max_attempts}): {exc}"
                    )
                    time.sleep(1)
                else:
                    print(
                        f"Brevo email delivery failed after "
                        f"{max_attempts} attempts: {exc}"
                    )
                    raise

    def send_otp_email(self, to_email: str, otp: str):
        return self.send_email(
            to_email=to_email,
            subject="Your Login OTP",
            body=f"Your OTP is {otp}. Valid for 5 minutes.",
        )
