import io
import time
from google.genai import types
from core.gemini_client import get_gemini_client
from core.multimodal_processor import process_input
from core.planner import plan_task
from core.memory import build_chat_history
from core.actions import suggest_actions
from rag.context_builder import build_context
from rag.rag_retriever import get_retriever

LLM_MODEL = "gemini-3.5-flash-lite"


def _pil_to_jpeg_part(img) -> types.Part:
    buf = io.BytesIO()
    rgb_img = img.convert("RGB") if img.mode != "RGB" else img
    rgb_img.save(buf, format="JPEG", quality=85, optimize=True)
    return types.Part.from_bytes(data=buf.getvalue(), mime_type="image/jpeg")


def _prepare_pipeline(user_query: str, screenshot_base64, db_messages: list, long_term_memories: list = None, query_vector=None):
    times = {}

    # 1. Memory Processing
    t0 = time.time()
    chat_history_text = build_chat_history(db_messages)
    times["memory"] = int((time.time() - t0) * 1000)

    # 2. Multimodal Input Normalization
    t0 = time.time()
    processed = process_input(screenshot_base64, user_query)
    times["perception"] = int((time.time() - t0) * 1000)

    # 3. Deterministic Planning
    t0 = time.time()
    plan = plan_task(processed, chat_history_text)
    times["planning"] = int((time.time() - t0) * 1000)

    # 4. RAG Retrieval (Strictly scoped to shared knowledge)
    t0 = time.time()
    rag_results = []
    if plan.get("requires_rag") and user_query:
        rag_results = get_retriever().retrieve(
            user_query,
            top_k=3,
            filter_type="knowledge",
            query_vector=query_vector,
        )
    times["retrieval"] = int((time.time() - t0) * 1000)

    # 5. Context Building
    t0 = time.time()
    final_prompt = build_context(
        user_query or "Analyze what is on my screen and help me.",
        processed,
        chat_history_text,
        rag_results,
        long_term_memories,
    )
    final_prompt = "INSTRUCTION: Provide math formulas in plain human-readable text (e.g. `(-b ± √(b² - 4ac)) / (2a)`) and NEVER in LaTeX.\n\n" + final_prompt
    times["context_fusion"] = int((time.time() - t0) * 1000)

    images = processed.get("pil_images") or []
    if images and plan.get("requires_vision"):
        contents = [final_prompt, *(_pil_to_jpeg_part(img) for img in images)]
    else:
        contents = final_prompt

    return contents, plan, times


def route_and_answer(user_query: str, screenshot_base64, db_messages: list, long_term_memories: list = None, query_vector=None):
    """Main Orchestrator for non-streaming endpoints."""
    contents, plan, times = _prepare_pipeline(user_query, screenshot_base64, db_messages, long_term_memories, query_vector=query_vector)

    t0 = time.time()
    client = get_gemini_client()
    try:
        if not client:
            raise RuntimeError("GEMINI_API_KEY not configured")
        response = client.models.generate_content(model=LLM_MODEL, contents=contents)
        ai_response_text = response.text or ""
    except Exception as e:
        ai_response_text = f"Error generating response: {e}"

    times["llm"] = int((time.time() - t0) * 1000)
    actions = suggest_actions(plan, ai_response_text)
    metrics = {
        "intent": plan.get("intent"),
        "rag_used": plan.get("requires_rag"),
        "vision_used": plan.get("requires_vision"),
        "latency_ms": times,
    }

    return {
        "response": ai_response_text,
        "actions": actions,
        "debug_metrics": metrics,
        "debug_info": metrics,
    }


def route_and_answer_stream(user_query: str, screenshot_base64, db_messages: list, long_term_memories: list = None, query_vector=None):
    """Streaming Orchestrator yielding token chunks and final metrics."""
    contents, plan, times = _prepare_pipeline(user_query, screenshot_base64, db_messages, long_term_memories, query_vector=query_vector)

    t0 = time.time()
    client = get_gemini_client()
    collected = []

    try:
        if not client:
            raise RuntimeError("GEMINI_API_KEY not configured")
        for chunk in client.models.generate_content_stream(model=LLM_MODEL, contents=contents):
            token = getattr(chunk, "text", None) or ""
            if token:
                collected.append(token)
                yield {"type": "token", "text": token}
    except Exception as e:
        err_text = f"Error generating response: {e}"
        collected.append(err_text)
        yield {"type": "token", "text": err_text}

    times["llm"] = int((time.time() - t0) * 1000)
    yield {
        "type": "done",
        "full_response": "".join(collected),
        "debug_metrics": {
            "intent": plan.get("intent"),
            "rag_used": plan.get("requires_rag"),
            "vision_used": plan.get("requires_vision"),
            "latency_ms": times,
        },
    }
