import time
import google.generativeai as genai
from core.multimodal_processor import process_input
from core.planner import plan_task
from core.memory import build_chat_history
from core.actions import suggest_actions
from rag.context_builder import build_context
from rag.rag_retriever import get_retriever

model = None
vision_model = None

def get_models():
    global model, vision_model
    if model is None:
        model = genai.GenerativeModel('gemini-3.5-flash-lite')
        vision_model = genai.GenerativeModel('gemini-3.5-flash-lite')
    return model, vision_model

def _prepare_pipeline(user_query: str, screenshot_base64, db_messages: list, long_term_memories: list = None):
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

    # 4. RAG Retrieval (Strictly scoped to shared knowledge, never another user's private memories)
    t0 = time.time()
    rag_results = []
    if plan.get("requires_rag") and user_query:
        rag_results = get_retriever().retrieve(user_query, top_k=3, filter_type="knowledge")
    times["retrieval"] = int((time.time() - t0) * 1000)

    # 5. Context Building
    t0 = time.time()
    final_prompt = build_context(user_query or "Analyze what is on my screen and help me.", processed, chat_history_text, rag_results, long_term_memories)
    final_prompt = "INSTRUCTION: Provide math formulas in plain human-readable text (e.g. `(-b ± √(b² - 4ac)) / (2a)`) and NEVER in LaTeX.\n\n" + final_prompt
    times["context_fusion"] = int((time.time() - t0) * 1000)

    images = processed.get("pil_images") or []
    content_payload = [final_prompt, *images] if (images and plan.get("requires_vision")) else final_prompt
    return content_payload, plan, times

def route_and_answer(user_query: str, screenshot_base64, db_messages: list, long_term_memories: list = None):
    """
    Main Orchestrator for non-streaming endpoints.
    """
    content_payload, plan, times = _prepare_pipeline(user_query, screenshot_base64, db_messages, long_term_memories)

    t0 = time.time()
    text_model, vis_model = get_models()
    active_model = vis_model if isinstance(content_payload, list) else text_model

    try:
        response = active_model.generate_content(content_payload)
        ai_response_text = response.text
    except Exception as e:
        ai_response_text = f"Error generating response: {e}"

    times["llm"] = int((time.time() - t0) * 1000)
    actions = suggest_actions(plan, ai_response_text)

    return {
        "response": ai_response_text,
        "actions": actions,
        "debug_metrics": {
            "intent": plan.get("intent"),
            "rag_used": plan.get("requires_rag"),
            "vision_used": plan.get("requires_vision"),
            "latency_ms": times
        },
        "debug_info": {
            "intent": plan.get("intent"),
            "rag_used": plan.get("requires_rag"),
            "vision_used": plan.get("requires_vision"),
            "latency_ms": times
        }
    }

def route_and_answer_stream(user_query: str, screenshot_base64, db_messages: list, long_term_memories: list = None):
    """
    Streaming Orchestrator yielding token chunks and final metrics.
    """
    content_payload, plan, times = _prepare_pipeline(user_query, screenshot_base64, db_messages, long_term_memories)

    t0 = time.time()
    text_model, vis_model = get_models()
    active_model = vis_model if isinstance(content_payload, list) else text_model
    collected = []

    try:
        stream = active_model.generate_content(content_payload, stream=True)
        for chunk in stream:
            try:
                token = chunk.text or ""
            except ValueError:
                token = ""
            if token:
                collected.append(token)
                yield {"type": "token", "text": token}
    except Exception as e:
        err_text = f"Error generating response: {e}"
        collected.append(err_text)
        yield {"type": "token", "text": err_text}

    times["llm"] = int((time.time() - t0) * 1000)
    full_response = "".join(collected)
    yield {
        "type": "done",
        "full_response": full_response,
        "debug_metrics": {
            "intent": plan.get("intent"),
            "rag_used": plan.get("requires_rag"),
            "vision_used": plan.get("requires_vision"),
            "latency_ms": times
        }
    }
