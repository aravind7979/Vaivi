import os
from dotenv import load_dotenv
from google import genai

load_dotenv()

_client = None


def get_gemini_client() -> genai.Client | None:
    """Returns a shared google-genai Client configured from GEMINI_API_KEY."""
    global _client
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        return None
    if _client is None:
        _client = genai.Client(api_key=api_key)
    return _client
