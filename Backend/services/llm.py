# DineIQ\Backend\services\llm.py

# ---------------------------------------------------------
# Library and Packages Import
# ---------------------------------------------------------
import inspect
import os
import threading
import time
from openai import OpenAI

from config import (
    LLM_MAX_RETRIES,
    LLM_RATE_LIMIT_SLEEP_SECONDS,
    LLM_TIMEOUT_SECONDS,
)

_GENAI_GLOBAL_LOCK = threading.Lock()


def _is_permanent_llm_error(exc: Exception) -> bool:
    """Return True for non-transient auth, validation, or missing-credential errors."""
    if isinstance(exc, (ValueError, TypeError, KeyError)):
        return True
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(getattr(exc, "resp", None), "status", None)
    if status is not None:
        try:
            if int(status) in (400, 401, 403, 404, 422):
                return True
        except (TypeError, ValueError):
            pass
    msg = str(exc).lower()
    if any(tok in msg for tok in ("invalid api key", "invalid_api_key", "unauthorized", "permission denied", "401", "403")):
        return True
    return False


def _supports_kwarg(fn, kwarg_name: str) -> bool:
    """Safely check via signature whether fn accepts kwarg_name or **kwargs."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD or param.name == kwarg_name:
            return True
    return False

# ---------------------------------------------------------
# Load environment variables from .env file
# ---------------------------------------------------------
from dotenv import load_dotenv
load_dotenv()

# ---------------------------------------------------------
# Class definition for Gemini LLM interactions
# ---------------------------------------------------------
class GeminiClient:
    """
    A single, reusable Gemini client.

    Pass a specific api_key to target a dedicated quota bucket.
    If omitted, falls back to GEMINI_API_KEY env var.

    Preferred usage — use named keys via services/dependencies.py:
        from services.dependencies import gemini_chatbot, gemini_menu, ...
    """

    # -------------------------------------------------------------------
    # 🔧 SETUP: Google Gemini
    # https://aistudio.google.com/api-keys
    # -------------------------------------------------------------------
    def __init__(
        self,
        api_key: str | None = None,
        model_name: str | None = None,
    ):
        """
        :param api_key: Gemini API key.
                        Provide a specific named key (e.g. GEMINI_API_KEY_CHATBOT)
                        for per-use-case quota isolation.
                        Defaults to GEMINI_API_KEY_COMMON env var if omitted.
        :param model_name: Gemini model name (defaults to GEMINI_MODEL env var)
        """
        self._api_key_override = api_key
        self._model_name_override = model_name
        self.api_key = api_key or os.getenv("GEMINI_API_KEY_COMMON")
        self.model_name = model_name or os.getenv("GEMINI_MODEL")
        self._model = None
        self._init_lock = threading.Lock()

    # -------------------------------------------------------------------
    # 🔧 Gemini LLM Init (lazy & thread-safe)
    # -------------------------------------------------------------------
    def _init_gemini(self):
        with self._init_lock:
            if self._model is not None:
                return self._model
            self.api_key = self._api_key_override or os.getenv("GEMINI_API_KEY_COMMON")
            self.model_name = self._model_name_override or os.getenv("GEMINI_MODEL")

            if not self.api_key:
                raise ValueError(
                    "No Gemini API key provided. "
                    "Pass api_key= or set GEMINI_API_KEY_COMMON in .env"
                )

            if not self.model_name:
                raise ValueError("GEMINI_MODEL is not set in .env")

            import google.generativeai as genai
            with _GENAI_GLOBAL_LOCK:
                genai.configure(api_key=self.api_key)
                self._model = genai.GenerativeModel(self.model_name)
            return self._model

    # Back-compat alias (used in categorization.py)
    def init_gemini(self):
        return self._init_gemini()

    def _generate_content_with_timeout(self, prompt: str):
        gen_fn = self._model.generate_content
        if _supports_kwarg(gen_fn, "request_options"):
            return gen_fn(prompt, request_options={"timeout": LLM_TIMEOUT_SECONDS})
        return gen_fn(prompt)

    # -------------------------------------------------------------------
    # 🧠 Gemini LLM Call with retry + backoff
    # -------------------------------------------------------------------
    def call_gemini_with_retry(
        self,
        prompt: str,
        max_retries: int | None = None,
        rate_limit_sleep: float | None = None,
        error_sleep: float = 2.0,
    ) -> str | None:
        """
        Call Gemini with bounded retry & backoff on transient errors only.
        """
        if self._model is None:
            self._init_gemini()
        attempts = max(1, max_retries if max_retries is not None else LLM_MAX_RETRIES)
        rl_sleep = rate_limit_sleep if rate_limit_sleep is not None else LLM_RATE_LIMIT_SLEEP_SECONDS

        for attempt in range(1, attempts + 1):
            try:
                response = self._generate_content_with_timeout(prompt)
                if response and getattr(response, "text", None):
                    return response.text

            except Exception as e:
                print(f"⚠️ Gemini call failed (attempt {attempt}): {e}")
                if _is_permanent_llm_error(e):
                    return None
                if attempt < attempts:
                    if "429" in str(e):
                        print(f"⏳ Rate limit hit. Waiting {rl_sleep}s...")
                        time.sleep(rl_sleep)
                    else:
                        time.sleep(error_sleep)

        return None

    # -------------------------------------------------------------------
    # 🧠 Gemini LLM Call — no retry (fast path)
    # -------------------------------------------------------------------
    def call_gemini(self, prompt: str) -> str | None:
        """
        Call Gemini once without any retry or backoff logic.

        :param prompt: Prompt to send to Gemini
        :return: Generated text or None
        """
        if self._model is None:
            self._init_gemini()
        try:
            response = self._generate_content_with_timeout(prompt)
            if response and getattr(response, "text", None):
                return response.text

        except Exception as e:
            print(f"⚠️ Gemini call failed: {e}")

        return None


# ---------------------------------------------------------
# Back-compat alias — GeminiClient_2 is no longer needed.
# Both clients in categorization.py now use the same class
# with different API keys (injected via dependencies.py).
# ---------------------------------------------------------
GeminiClient_2 = GeminiClient


# ---------------------------------------------------------
# Class definition for Groq LLM interactions
# ---------------------------------------------------------
class GroqClient:
    # -------------------------------------------------------------------
    # 🔧 SETUP: Groq
    # https://console.groq.com/
    # -------------------------------------------------------------------
    def __init__(
        self,
        api_key: str | None = None,
        model_name: str | None = None,
    ):
        """
        :param api_key: Groq API key (defaults to GROQ_API_KEY env var)
        :param model_name: Groq model (defaults to GROQ_MODEL env var)
        """
        self._api_key_override = api_key
        self._model_name_override = model_name
        self.api_key = api_key or os.getenv("GROQ_API_KEY")
        self.model_name = model_name or os.getenv("GROQ_MODEL", "llama3-70b-8192")
        self._client = None
        self._init_lock = threading.Lock()

    def _init_groq(self):
        with self._init_lock:
            if self._client is not None:
                return self._client
            self.api_key = self._api_key_override or os.getenv("GROQ_API_KEY")
            self.model_name = self._model_name_override or os.getenv("GROQ_MODEL", "llama3-70b-8192")

            if not self.api_key:
                raise ValueError("GROQ_API_KEY missing")

            # Initialize standard OpenAI client pointing to Groq with bounded timeout
            self._client = OpenAI(
                api_key=self.api_key,
                base_url="https://api.groq.com/openai/v1",
                timeout=LLM_TIMEOUT_SECONDS,
            )
            return self._client

    # -------------------------------------------------------------------
    # 🧠 Groq LLM Call (with bounded transient retry)
    # -------------------------------------------------------------------
    def call_groq_with_retry(
        self,
        prompt: str,
        max_retries: int | None = None,
        rate_limit_sleep: float | None = None,
    ) -> str | None:
        """
        Call Groq with bounded retry logic on transient errors only.
        """
        if self._client is None:
            self._init_groq()
        attempts = max(1, max_retries if max_retries is not None else LLM_MAX_RETRIES)
        rl_sleep = rate_limit_sleep if rate_limit_sleep is not None else LLM_RATE_LIMIT_SLEEP_SECONDS

        for attempt in range(1, attempts + 1):
            try:
                response = self._client.chat.completions.create(
                    model=self.model_name,
                    messages=[{"role": "user", "content": prompt}],
                    temperature=0.7,
                )
                return response.choices[0].message.content

            except Exception as e:
                print(f"⚠️ Groq call failed (attempt {attempt}): {e}")
                if _is_permanent_llm_error(e):
                    return None
                if attempt < attempts:
                    if "429" in str(e):
                        time.sleep(rl_sleep)
                    else:
                        time.sleep(1)
        return None

# ---------------------------------------------------------
# Class definition for Claude LLM interactions
# ---------------------------------------------------------
class ClaudeClient:
    # -------------------------------------------------------------------
    # 🔧 SETUP: Claude (Anthropic)
    # https://console.anthropic.com/
    # -------------------------------------------------------------------
    def __init__(
        self,
        api_key: str | None = None,
        model_name: str | None = None,
    ):
        self.api_key    = api_key or os.getenv("CLAUDE_API_KEY")
        self.model_name = model_name or os.getenv(
            "CLAUDE_MODEL", "claude-3-haiku-20240307"
        )

        if not self.api_key:
            raise ValueError("CLAUDE_API_KEY missing")

        if not self.model_name:
            raise ValueError("CLAUDE_MODEL missing")

        self._client = self._init_claude()

    def _init_claude(self):
        import anthropic
        return anthropic.Anthropic(api_key=self.api_key)

    def call_claude(self, prompt: str, max_tokens: int = 1024) -> str | None:
        try:
            response = self._client.messages.create(
                model=self.model_name,
                max_tokens=max_tokens,
                messages=[{"role": "user", "content": prompt}],
            )
            return response.content[0].text
        except Exception as e:
            print(f"⚠️ Claude call failed: {e}")
            return None
