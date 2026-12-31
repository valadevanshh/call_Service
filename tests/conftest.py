"""Keep the suite away from a developer's real .env and phone-company settings."""
import os
from pathlib import Path

# settings.py loads ENV_FILE or .env at import. Point it at a file that is not there
# before any test module imports the service.
os.environ["ENV_FILE"] = str(Path(__file__).resolve().parent / "no-such.env")
os.environ["TELEPHONY_PROVIDER"] = "plivo"
os.environ.setdefault("APP_ENV", "dev")

for name in (
    "GEMINI_API_KEY", "VOICE_OPENAI_API_KEY", "FOUNDRY_ENDPOINT", "FOUNDRY_KEY",
    "PLIVO_AUTH_ID", "PLIVO_AUTH_TOKEN", "PLIVO_FROM_NUMBER",
    "EXOTEL_ACCOUNT_SID", "EXOTEL_API_KEY", "EXOTEL_API_TOKEN", "EXOTEL_FROM_NUMBER",
    "EXOTEL_APP_ID", "EXOTEL_SUBDOMAIN", "GENERATE_VOICE_SAMPLES",
):
    os.environ.pop(name, None)
