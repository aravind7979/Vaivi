import os
import io
import json
import time
import base64
from datetime import timedelta
from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Depends, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from fastapi.security import OAuth2PasswordRequestForm
from pydantic import BaseModel
from dotenv import load_dotenv
from PIL import Image
from sqlalchemy.orm import Session
from sqlalchemy import text

from database import engine, get_db
import models
import auth
from core.orchestrator import route_and_answer, route_and_answer_stream
from core.planner import plan_task
from core.memory import get_recent_memory, save_message, get_long_term_memories
from rag.rag_retriever import get_retriever
from tasks import generate_chat_title_task, extract_memory_task

# Feature flag for local title generation
ENABLE_LOCAL_TITLE_GENERATION = True
models.Base.metadata.create_all(bind=engine)

load_dotenv()

app = FastAPI(title="Vaivi AI Backend")

# CORS configuration (defaults to permissive for desktop/local dev; set CORS_ORIGINS in prod if restricting)
cors_origins_env = os.getenv("CORS_ORIGINS", "")
allow_origins = [o.strip() for o in cors_origins_env.split(",") if o.strip()] or ["*"]

app.add_middleware(
    CORSMiddleware,
    allow_origins=allow_origins,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Gemini API Key check
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
if not GEMINI_API_KEY:
    print("WARNING: GEMINI_API_KEY not found in environment")

@app.get("/api/health")
async def health_check(db: Session = Depends(get_db)):
    try:
        db.execute(text("SELECT 1"))
    except Exception as db_err:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Database connection error: {db_err}"
        )
    
    from cache import redis_client
    if redis_client:
        try:
            redis_client.ping()
        except Exception as redis_err:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Redis connection error: {redis_err}"
            )
    return {"status": "healthy"}

# --- Schemas ---
class UserCreate(BaseModel):
    email: str
    password: str

class AskRequest(BaseModel):
    query: str
    context: str | None = None
    chat_id: int | None = None

class ChatCreate(BaseModel):
    title: str

# --- Auth Endpoints ---
@app.post("/api/signup")
async def signup(user: UserCreate, db: Session = Depends(get_db)):
    db_user = db.query(models.User).filter(models.User.email == user.email).first()
    if db_user:
        raise HTTPException(status_code=400, detail="Email already registered")
    
    hashed_password = auth.get_password_hash(user.password)
    new_user = models.User(email=user.email, hashed_password=hashed_password)
    db.add(new_user)
    db.commit()
    db.refresh(new_user)
    
    access_token_expires = timedelta(minutes=auth.ACCESS_TOKEN_EXPIRE_MINUTES)
    access_token = auth.create_access_token(
        data={"sub": new_user.email}, expires_delta=access_token_expires
    )
    return {"access_token": access_token, "token_type": "bearer"}

@app.post("/api/login")
async def login(form_data: OAuth2PasswordRequestForm = Depends(), db: Session = Depends(get_db)):
    user = db.query(models.User).filter(models.User.email == form_data.username).first()
    
    if not user or not auth.verify_password(form_data.password, user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    
    access_token_expires = timedelta(minutes=auth.ACCESS_TOKEN_EXPIRE_MINUTES)
    access_token = auth.create_access_token(
        data={"sub": user.email}, expires_delta=access_token_expires
    )
    
    return {"access_token": access_token, "token_type": "bearer"}

@app.get("/api/me")
async def read_users_me(current_user: models.User = Depends(auth.get_current_user)):
    return {
        "email": current_user.email,
        "shortcut_keys": current_user.shortcut_keys
    }

# --- Chat Storage ---
@app.post("/api/chats")
async def create_chat(chat: ChatCreate, db: Session = Depends(get_db), current_user: models.User = Depends(auth.get_current_user)):
    new_chat = models.Chat(title=chat.title, user_id=current_user.id)
    db.add(new_chat)
    db.commit()
    db.refresh(new_chat)
    return new_chat

@app.get("/api/chats")
async def get_chats(db: Session = Depends(get_db), current_user: models.User = Depends(auth.get_current_user)):
    return db.query(models.Chat)\
        .filter(models.Chat.user_id == current_user.id)\
        .order_by(models.Chat.updated_at.desc())\
        .all()

@app.get("/api/chats/{chat_id}/messages")
async def get_chat_messages(chat_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(auth.get_current_user)):
    chat = db.query(models.Chat)\
        .filter(models.Chat.id == chat_id, models.Chat.user_id == current_user.id)\
        .first()
    
    if not chat:
        raise HTTPException(status_code=404, detail="Chat not found")
    
    return chat.messages

@app.delete("/api/chats/{chat_id}")
async def delete_chat(chat_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(auth.get_current_user)):
    chat = db.query(models.Chat)\
        .filter(models.Chat.id == chat_id, models.Chat.user_id == current_user.id)\
        .first()
    
    if not chat:
        raise HTTPException(status_code=404, detail="Chat not found")
    
    db.delete(chat)
    db.commit()
    return {"status": "deleted"}

# --- AI Endpoints ---
def _maybe_queue_title(chat, query_text: str):
    if ENABLE_LOCAL_TITLE_GENERATION and chat and chat.title == "New Chat" and query_text and query_text.strip():
        try:
            generate_chat_title_task.delay(chat.id, query_text)
        except Exception as e:
            print(f"Title generation queuing failed: {e}")

def _maybe_queue_memory(user_id: int, query_text: str):
    if query_text and query_text.strip():
        try:
            extract_memory_task.delay(user_id, query_text)
        except Exception as e:
            print(f"Memory extraction queuing failed: {e}")

def _compute_query_vector_once(query_text: str):
    """Embeds the query once only when RAG/semantic lookup is actually useful."""
    if not query_text or not query_text.strip():
        return None
    plan = plan_task({"user_query": query_text})
    if not plan.get("requires_rag"):
        return None
    return get_retriever().embed_text(query_text)

@app.post("/api/ask")
async def ask_assistant(request: AskRequest, db: Session = Depends(get_db), current_user: models.User = Depends(auth.get_current_user)):
    if not GEMINI_API_KEY:
        raise HTTPException(status_code=500, detail="Gemini API Key missing")

    chat = None
    recent_msgs = []
    if request.chat_id:
        chat = db.query(models.Chat)\
            .filter(models.Chat.id == request.chat_id, models.Chat.user_id == current_user.id)\
            .first()
        if chat:
            recent_msgs = get_recent_memory(db, chat.id, current_user.id, limit=10)
            save_message(db, chat.id, current_user.id, "user", request.query)
            _maybe_queue_title(chat, request.query)

    try:
        q_vec = _compute_query_vector_once(request.query)
        ltm = get_long_term_memories(db, current_user.id, request.query, query_vector=q_vec)
        if request.context and request.context.strip():
            ltm = [f"User custom instruction: {request.context.strip()}"] + ltm

        result = route_and_answer(request.query, screenshot_base64=None, db_messages=recent_msgs, long_term_memories=ltm, query_vector=q_vec)
        ai_text = result["response"]

        if chat:
            save_message(db, chat.id, current_user.id, "ai", ai_text)

        _maybe_queue_memory(current_user.id, request.query)
        return {"response": ai_text, "debug_metrics": result.get("debug_metrics")}

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/chat-with-media")
async def chat_with_media(
    files: list[UploadFile] = File(...),
    query: str = Form(None),
    chat_id: int = Form(None),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user)
):
    if not GEMINI_API_KEY:
        raise HTTPException(status_code=500, detail="Gemini API Key missing")

    try:
        chat = None
        recent_msgs = []
        if chat_id:
            chat = db.query(models.Chat)\
                .filter(models.Chat.id == chat_id, models.Chat.user_id == current_user.id)\
                .first()
            if chat:
                recent_msgs = get_recent_memory(db, chat.id, current_user.id, limit=10)
                if query:
                    save_message(db, chat.id, current_user.id, "user", f"[Screen Context] {query}")
                    _maybe_queue_title(chat, query)

        screenshot_base64 = None
        if files:
            image_bytes = await files[0].read()
            screenshot_base64 = base64.b64encode(image_bytes).decode('utf-8')

        q_vec = _compute_query_vector_once(query)
        ltm = get_long_term_memories(db, current_user.id, query, query_vector=q_vec)
        result = route_and_answer(query or "Analyze this screen", screenshot_base64=screenshot_base64, db_messages=recent_msgs, long_term_memories=ltm, query_vector=q_vec)
        ai_text = result["response"]

        if chat:
            save_message(db, chat.id, current_user.id, "ai", ai_text)

        _maybe_queue_memory(current_user.id, query)
        return {"response": ai_text, "debug_metrics": result.get("debug_metrics")}

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/chat/stream")
async def chat_stream(
    files: list[UploadFile] | None = File(None),
    query: str = Form(""),
    chat_id: int | None = Form(None),
    context: str = Form(""),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user)
):
    if not GEMINI_API_KEY:
        raise HTTPException(status_code=500, detail="Gemini API Key missing")

    chat = None
    recent_msgs = []
    if chat_id:
        chat = db.query(models.Chat)\
            .filter(models.Chat.id == chat_id, models.Chat.user_id == current_user.id)\
            .first()
        if chat:
            recent_msgs = get_recent_memory(db, chat.id, current_user.id, limit=10)
            user_content = f"[Screen Context] {query}" if (files and query) else (query or "[Screen Context]")
            save_message(db, chat.id, current_user.id, "user", user_content)
            _maybe_queue_title(chat, query or "Screen Analysis")

    screenshot_base64 = None
    if files:
        image_bytes = await files[0].read()
        if image_bytes:
            screenshot_base64 = base64.b64encode(image_bytes).decode('utf-8')

    effective_query = query.strip() or "Analyze what is on my screen and help me."
    q_vec = _compute_query_vector_once(query.strip())
    ltm = get_long_term_memories(db, current_user.id, effective_query, query_vector=q_vec)
    if context and context.strip():
        ltm = [f"User custom instruction: {context.strip()}"] + ltm

    def event_generator():
        full_response = ""
        debug_metrics = {}
        for event in route_and_answer_stream(effective_query, screenshot_base64=screenshot_base64, db_messages=recent_msgs, long_term_memories=ltm, query_vector=q_vec):
            if event["type"] == "token":
                yield f"data: {json.dumps({'token': event['text']})}\n\n"
            elif event["type"] == "done":
                full_response = event["full_response"]
                debug_metrics = event.get("debug_metrics", {})

        if chat and full_response:
            save_message(db, chat.id, current_user.id, "ai", full_response)
        _maybe_queue_memory(current_user.id, query)

        yield f"data: {json.dumps({'done': True, 'debug_metrics': debug_metrics})}\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    )

@app.post("/api/query")
async def unified_copilot_query(
    files: list[UploadFile] | None = None,
    query: str = Form(""),
    chat_id: int = Form(None),
    mode: str = Form("assist"),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(auth.get_current_user)
):
    """
    Unified Copilot Route:
    Perception -> Planning -> Context Fusion -> Orchestrator -> Result
    """
    start_time = time.time()
    
    pil_images = []
    if files:
        for file in files:
            image_bytes = await file.read()
            pil_images.append(Image.open(io.BytesIO(image_bytes)))
            
    # Load memory 
    chat_history = get_recent_memory(db, chat_id, current_user.id, limit=10)
    
    # Save user query
    if chat_id:
        chat = db.query(models.Chat).filter(models.Chat.id == chat_id, models.Chat.user_id == current_user.id).first()
        db_msg = f"[Screen] {query}" if pil_images else query
        save_message(db, chat_id, current_user.id, "user", db_msg)
        
        # Local Title Generation (Asynchronous via Celery)
        if chat and ENABLE_LOCAL_TITLE_GENERATION and chat.title == "New Chat" and len(query.strip()) > 0:
            try:
                generate_chat_title_task.delay(chat.id, query)
            except Exception as e:
                print(f"Title generation queuing failed: {e}")

    # Long-Term Memory (Hybrid Retrieval)
    ltm = get_long_term_memories(db, current_user.id, query)

    # Route and Answer
    result = route_and_answer(query, pil_images, chat_history, long_term_memories=ltm)
    ai_response = result["response"]
    
    # Save Assistant Response
    if chat_id:
        save_message(db, chat_id, current_user.id, "ai", ai_response)
        
    # Extract memory asynchronously via Celery
    try:
        extract_memory_task.delay(current_user.id, query)
    except Exception as e:
        print(f"Memory extraction queuing failed: {e}")

    elapsed_ms = int((time.time() - start_time) * 1000)
    result["debug_info"]["latency_ms"] = elapsed_ms
    
    return {
        "response": ai_response,
        "debug_info": result["debug_info"]
    }