import re

GREETING_WORDS = {
    "hi", "hello", "hey", "yo", "sup", "hola", "namaste",
    "thanks", "thank", "ok", "okay", "bye", "goodbye", "cool", "nice"
}

def plan_task(processed_input, chat_history_text=""):
    """
    Fast, zero-latency deterministic intent & pipeline router.
    Avoids burning an extra LLM round-trip on every query.
    """
    query = (processed_input.get("user_query") or "").strip()
    has_image = bool(processed_input.get("screenshot_base64") or processed_input.get("pil_images"))
    lower_q = query.lower()

    # Determine intent
    intent = "qa"
    if any(k in lower_q for k in ("error", "bug", "exception", "traceback", "fix", "fail", "crash", "issue", "broken", "not working")):
        intent = "debug"
    elif any(k in lower_q for k in ("summarize", "summary", "tl;dr", "tldr", "overview")):
        intent = "summarize"
    elif any(k in lower_q for k in ("explain", "how does", "what is", "why does", "difference between")):
        intent = "explain"
    elif any(k in lower_q for k in ("write", "create", "build", "implement", "refactor", "generate")):
        intent = "action"

    # Skip RAG for empty queries or pure short greetings
    tokens = re.findall(r"[a-zA-Z0-9]+", lower_q)
    is_greeting = bool(tokens) and len(tokens) <= 3 and all(t in GREETING_WORDS for t in tokens)
    requires_rag = bool(tokens) and not is_greeting and len(tokens) >= 2

    return {
        "intent": intent,
        "requires_rag": requires_rag,
        "requires_vision": has_image,
        "response_type": "text"
    }
