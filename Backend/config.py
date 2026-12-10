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

# Google sheets sync (defaults to False for safe local/dev startup)
GOOGLE_SHEETS_SYNC = os.getenv("GOOGLE_SHEETS_SYNC", "false").strip().lower() in ("true", "1", "yes")