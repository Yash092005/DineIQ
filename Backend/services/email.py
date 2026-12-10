# DineIQ\Backend\services\email.py

# ---------------------------------------------------------
# Library and Packages Import
# ---------------------------------------------------------
import os
import smtplib
import ssl
import time
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart

from config import SMTP_MAX_RETRIES, SMTP_TIMEOUT_SECONDS

# ---------------------------------------------------------
# Load environment variables from .env file
# ---------------------------------------------------------
from dotenv import load_dotenv
load_dotenv()


# ---------------------------------------------------------
# Class definition for Gmail interactions
# ---------------------------------------------------------
class GmailClient:

    # -------------------------------------------------------------------
    # 🔧 SETUP: Gmail SMTP (App Password)
    # 
    # Instead of OAuth, we use an App Password which works reliably on servers.
    # 1. Go to Google Account -> Security -> 2-Step Verification
    # 2. Scrolls to bottom -> App Passwords
    # 3. Create new app name "DineIQ" -> Copy the 16-char password
    # 4. Update .env with:
    #    GMAIL_USER="your-email@gmail.com"
    #    GMAIL_APP_PASSWORD="xxxx xxxx xxxx xxxx"
    # -------------------------------------------------------------------

    def __init__(self):
        """
        Initialize GmailClient with credentials from environment variables.
        """
        self.gmail_user = os.getenv("GMAIL_USER")
        self.gmail_app_password = os.getenv("GMAIL_APP_PASSWORD")

    # -------------------------------------------------------------------
    # ✉️ Send Email
    # -------------------------------------------------------------------
    def send_email(
        self,
        to_email: str,
        subject: str,
        body: str,
    ):
        """
        Send a plain-text email using Gmail SMTP with bounded timeout and
        transient-only retry (never retries auth or validation errors).
        """
        if not self.gmail_user or not self.gmail_app_password:
            print("❌ GMAIL_USER or GMAIL_APP_PASSWORD not set in .env")
            raise ValueError("Gmail credentials not configured.")

        if not to_email or not str(to_email).strip():
            raise ValueError("Recipient email is required.")

        # Create message container
        msg = MIMEMultipart()
        msg['From'] = self.gmail_user
        msg['To'] = to_email
        msg['Subject'] = subject

        # Attach body
        msg.attach(MIMEText(body, 'plain'))

        context = ssl.create_default_context()
        max_attempts = max(1, SMTP_MAX_RETRIES)

        for attempt in range(1, max_attempts + 1):
            try:
                with smtplib.SMTP_SSL(
                    "smtp.gmail.com",
                    465,
                    context=context,
                    timeout=SMTP_TIMEOUT_SECONDS,
                ) as server:
                    server.login(self.gmail_user, self.gmail_app_password)
                    server.sendmail(self.gmail_user, to_email, msg.as_string())

                print(f"✅ Email sent to {to_email}")
                return
            except (
                smtplib.SMTPAuthenticationError,
                smtplib.SMTPRecipientsRefused,
                smtplib.SMTPSenderRefused,
                ValueError,
            ) as e:
                print(f"🔥 Permanent email failure: {e}")
                raise
            except (smtplib.SMTPServerDisconnected, TimeoutError, OSError) as e:
                if attempt < max_attempts:
                    print(f"⚠️ Transient SMTP error (attempt {attempt}/{max_attempts}): {e}")
                    time.sleep(1)
                else:
                    print(f"🔥 Failed to send email after {max_attempts} attempts: {e}")
                    raise
            except Exception as e:
                print(f"🔥 Failed to send email: {e}")
                raise

    # -------------------------------------------------------------------
    # 🔐 Send OTP (thin wrapper)
    # -------------------------------------------------------------------
    def send_otp_email(self, to_email: str, otp: str):
        self.send_email(
            to_email=to_email,
            subject="Your Login OTP",
            body=f"Your OTP is {otp}. Valid for 5 minutes.",
        )


# test hook
# if __name__ == "__main__":
#     self = GmailClient()
    
#     self.init_service()

#     self.send_otp_email(to_email="UmangHere@gmail.com", otp='123456')

    

