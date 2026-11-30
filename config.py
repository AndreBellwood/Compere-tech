import os
from dotenv import load_dotenv

load_dotenv()


def get_config_val(key: str, default: str = "") -> str:
    """Retrieves configuration value from Streamlit Secrets or Environment Variables."""
    try:
        import streamlit as st
        if hasattr(st, "secrets") and key in st.secrets:
            return str(st.secrets[key])
    except Exception:
        pass
    return os.getenv(key, default)


# 1. LLM provider: "openrouter" (OpenRouter, OpenAI-compatible; default) or "gemini" (Google Gemini via OpenAI-compatible API)
LLM_PROVIDER = get_config_val("LLM_PROVIDER", "openrouter").strip().lower()

# 2. OpenRouter API Key (primary free-tier provider; loaded securely from .env or st.secrets)
OPENROUTER_API_KEY = get_config_val("OPENROUTER_API_KEY", "")

# 3. Google AI Studio / Gemini API Key (optional fallback provider; retained so the Gemini setup still works)
LLM_API_KEY = get_config_val("LLM_API_KEY", "")

# 4. OpenAI-compatible base URL (resolved per provider; override with LLM_BASE_URL)
if LLM_PROVIDER == "gemini":
    LLM_BASE_URL = get_config_val("LLM_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai/")
else:
    LLM_BASE_URL = get_config_val("LLM_BASE_URL", "https://openrouter.ai/api/v1")

# 5. Provider-specific model defaults (free-tier friendly)
GEMINI_MODEL = get_config_val("GEMINI_MODEL", "gemini-2.5-flash-lite")
OPENROUTER_MODEL = get_config_val("OPENROUTER_MODEL", "google/gemini-2.0-flash-lite:free")

# 6. Active Model name (resolved dynamically based on LLM_PROVIDER)
raw_model = get_config_val("LLM_MODEL", "").strip()
if LLM_PROVIDER == "gemini":
    LLM_MODEL = raw_model if raw_model else GEMINI_MODEL
else:
    LLM_MODEL = raw_model if raw_model else OPENROUTER_MODEL

# 7. Optional Beta Passkey protection (leave empty to disable gate)
BETA_ACCESS_CODE = get_config_val("BETA_ACCESS_CODE", "")


