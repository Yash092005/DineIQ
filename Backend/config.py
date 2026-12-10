# =======================
# Configuration File
# =======================
import os
from pathlib import Path
from dotenv import load_dotenv

ENV_PATH = Path(__file__).resolve().parent / ".env"

# Load Backend/.env regardless of current working directory (preserves existing env vars)
load_dotenv(dotenv_path=ENV_PATH, override=False)

# --- Batching & Rate Limiting ---
BATCH_SIZE = 5
REQUEST_DELAY = 2        # seconds between calls
MAX_RETRIES = 3
RETRY_DELAY = 5          # seconds before retry

# --- External API Timeouts & Bounded Retries ---
SMTP_TIMEOUT_SECONDS = float(os.getenv("SMTP_TIMEOUT_SECONDS", "15"))
SMTP_MAX_RETRIES = int(os.getenv("SMTP_MAX_RETRIES", "2"))
LLM_TIMEOUT_SECONDS = float(os.getenv("LLM_TIMEOUT_SECONDS", "30"))
LLM_MAX_RETRIES = int(os.getenv("LLM_MAX_RETRIES", "2"))
LLM_RATE_LIMIT_SLEEP_SECONDS = float(os.getenv("LLM_RATE_LIMIT_SLEEP_SECONDS", "5"))
EXTERNAL_MENU_TIMEOUT_SECONDS = float(os.getenv("EXTERNAL_MENU_TIMEOUT_SECONDS", "15"))

# Google sheets sync (defaults to False for safe local/dev startup)
GOOGLE_SHEETS_SYNC = os.getenv("GOOGLE_SHEETS_SYNC", "false").strip().lower() in ("true", "1", "yes")