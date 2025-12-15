from fastapi import FastAPI, UploadFile, File, Form, HTTPException, BackgroundTasks, Depends, status, Body
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from pydantic import BaseModel
import os
import uuid
import subprocess
import shutil
import json
import time
import requests
import re
import hashlib
from datetime import datetime, timedelta
from groq import Groq
import concurrent.futures
from typing import Optional, List, Dict
from sqlalchemy import create_engine, Column, Integer, String, Text, ForeignKey, DateTime
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker, Session, relationship
from passlib.context import CryptContext
from jose import JWTError, jwt

# --- Configuration ---
app = FastAPI(title="Podcast Insight API")

# 允许跨域
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"], 
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

GROQ_API_KEY = os.environ.get("GROQ_API_KEY") or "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"
TEMP_DIR = "temp_files"
DATA_DIR = "data"
os.makedirs(TEMP_DIR, exist_ok=True)
os.makedirs(DATA_DIR, exist_ok=True)

# --- Database Setup (SQLite) ---
SQLALCHEMY_DATABASE_URL = "sqlite:///./data/users.db"
engine = create_engine(SQLALCHEMY_DATABASE_URL, connect_args={"check_same_thread": False})
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()

class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True, index=True)
    username = Column(String, unique=True, index=True)
    hashed_password = Column(String)
    history_items = relationship("HistoryItem", back_populates="owner")

class HistoryItem(Base):
    __tablename__ = "history"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"))
    title = Column(String)
    created_at = Column(DateTime, default=datetime.utcnow)
    data_json = Column(Text) # Stores the full JSON result
    owner = relationship("User", back_populates="history_items")

Base.metadata.create_all(bind=engine)

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

# --- Auth Configuration ---
SECRET_KEY = "your-secret-key-change-this-in-production"
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 30000 

# SWITCHED TO PBKDF2_SHA256 to avoid bcrypt 72 bytes limit issues entirely
pwd_context = CryptContext(schemes=["pbkdf2_sha256"], deprecated="auto")
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="api/auth/token")

# --- Pydantic Models ---
class UserCreate(BaseModel):
    username: str
    password: str

class Token(BaseModel):
    access_token: str
    token_type: str

class HistoryResponse(BaseModel):
    id: int
    title: str
    created_at: datetime
    data: dict

    class Config:
        orm_mode = True

class ChatRequest(BaseModel):
    message: str
    context: Dict # The podcast analysis result to give context to the AI

# --- Auth Helpers ---
def verify_password(plain_password, hashed_password):
    return pwd_context.verify(plain_password, hashed_password)

def get_password_hash(password):
    return pwd_context.hash(password)

def create_access_token(data: dict, expires_delta: Optional[timedelta] = None):
    to_encode = data.copy()
    if expires_delta:
        expire = datetime.utcnow() + expires_delta
    else:
        expire = datetime.utcnow() + timedelta(minutes=15)
    to_encode.update({"exp": expire})
    encoded_jwt = jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)
    return encoded_jwt

async def get_current_user(token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)):
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        username: str = payload.get("sub")
        if username is None:
            raise credentials_exception
    except JWTError:
        raise credentials_exception
    user = db.query(User).filter(User.username == username).first()
    if user is None:
        raise credentials_exception
    return user

# --- Helpers ---

def get_real_audio_url(url):
    headers = {"User-Agent": "Mozilla/5.0"}
    try:
        response = requests.get(url, headers=headers, timeout=10, stream=True)
        content_type = response.headers.get('Content-Type', '')
        if 'audio' in content_type or url.endswith(('.m4a', '.mp3')):
            return url
        match = re.search(r'(https?://[^\s"\'<>]+\.(?:m4a|mp3))', response.text)
        if match: return match.group(1)
        return None
    except:
        return None

def format_time(seconds):
    hours = seconds // 3600
    minutes = (seconds % 3600) // 60
    secs = seconds % 60
    if hours > 0:
        return f"{int(hours):02d}:{int(minutes):02d}:{int(secs):02d}"
    else:
        return f"{int(minutes):02d}:{int(secs):02d}"

def transcribe_chunk(client, chunk_file):
    for _ in range(3):
        try:
            with open(chunk_file, "rb") as file:
                return client.audio.transcriptions.create(
                    file=(chunk_file, file.read()),
                    model="whisper-large-v3-turbo",
                    language="zh",
                    response_format="verbose_json"
                )
        except Exception as e:
            print(f"Chunk failed: {e}")
            time.sleep(1)
    return None

def generate_summary_json(client, transcript):
    prompt = """你是一位“研究型播客精读师 + 知识管理专家”。目标是将播客文字稿转成可反复复习的【深度长篇学习笔记】。
    
    【硬性规则：防幻觉 & 深度】
    1. 所有结论必须附带出处定位（如 [mm:ss]）。
    2. 禁止脑补，未提及内容标注“无法确定”。
    3. 内容要详实、有深度，不要流水账。请输出简体中文。

    【输出格式要求】
    必须严格输出合法的 JSON 格式。结构如下：
    {{
        "title": "播客标题 (精准概括)",
        "overview": {{
            "type": "访谈/圆桌/独白",
            "participants": "Host与Guest身份背景 (带出处)",
            "coreIssue": "核心议题与冲突 (2-3句)",
            "summary": "一页纸概览：包含核心议题、适合人群、对话类型。请写成一段通顺的深度摘要 (300字以上)。"
        }},
        "coreConclusions": [
            {{
                "role": "Guest观点 / Host总结 / 双方共识 / 争议未决",
                "point": "核心结论 (结论是什么)",
                "basis": "依据与理由 (来自文字稿，详实)",
                "source": "[mm:ss]"
            }}
        ],
        "topicBlocks": [
            {{
                "title": "主题模块标题",
                "scope": "[mm:ss - mm:ss]",
                "coreView": "核心观点总结 (2-4句深度解析，非流水账)。包含精彩金句或原话摘录。"
            }}
        ],
        "concepts": [
            {{
                "term": "关键概念/行业黑话",
                "definition": "通俗定义 (结合语境解释)",
                "source": "Host/Guest",
                "context": "解决了什么解释任务/支撑哪条结论",
                "timestamp": "[mm:ss]"
            }}
        ],
        "cases": [
            {{
                "story": "案例/故事/比喻 (复述关键细节)",
                "provesPoint": "用来证明哪个观点",
                "source": "[mm:ss]"
            }}
        ],
        "actionableAdvice": [
            "可落地行动建议1 (迁移到工作/生活，具体详细)",
            "可落地行动建议2 (下一步具体做什么)"
        ],
        "criticalReview": "谬误/局限性检查：以批判性思维审视，是否存在幸存者偏差、特定背景限制或逻辑跳跃？无情指出同意与反对之处。"
    }}

    ---
    文字稿（请基于全文进行深度综合，不要遗漏后半部分的重要观点）：
    {transcript}"""

    try:
        response = client.chat.completions.create(
            # 使用用户指定的 openai/gpt-oss-20b
            model="openai/gpt-oss-20b",
            messages=[
                {"role": "system", "content": "你是一个只输出 JSON 的 API。你必须生成非常详尽、深度的内容，绝对禁止简短的概括。每个结论都要有充分的论据支持。"},
                {"role": "user", "content": prompt.format(transcript=transcript[:60000])} 
            ],
            temperature=0.2,
            max_tokens=8192,
            response_format={"type": "json_object"}
        )
        return json.loads(response.choices[0].message.content)
    except Exception as e:
        print(f"Summary Error: {e}")
        # 返回一个包含错误信息的伪造结果，避免前端空白
        return {
            "title": "AI 总结生成失败",
            "overview": {
                "summary": f"后端模型调用出错，请检查 API Key 或模型名称。\n错误详情: {str(e)}",
                "type": "Error",
                "participants": "System",
                "coreIssue": "Backend Error"
            },
            "coreConclusions": [],
            "topicBlocks": [],
            "concepts": [],
            "cases": [],
            "actionableAdvice": [],
            "criticalReview": "请检查 backend.py 中的 model 参数是否为 Groq 支持的模型。"
        }

# --- Core Logic ---

async def process_audio_logic(source_type: str, user_id: int, url: str = None, file_path: str = None, session_id: str = ""):
    client = Groq(api_key=GROQ_API_KEY)
    temp_base = os.path.join(TEMP_DIR, session_id)
    temp_source = ""
    
    try:
        yield f"data: {json.dumps({'stage': 'downloading', 'percent': 10, 'msg': 'Downloading audio...'})}\n\n"
        
        if source_type == "url":
            real_url = get_real_audio_url(url)
            if not real_url:
                raise Exception("Invalid URL")
            temp_source = f"{temp_base}.m4a"
            with requests.get(real_url, stream=True) as r:
                r.raise_for_status()
                with open(temp_source, 'wb') as f:
                    for chunk in r.iter_content(1024*1024): f.write(chunk)
        else:
            temp_source = file_path 
            if not os.path.exists(temp_source):
                 raise Exception("File upload failed")

        yield f"data: {json.dumps({'stage': 'processing', 'percent': 30, 'msg': 'Slicing audio...'})}\n\n"
        
        mp3_source = f"{temp_base}.mp3"
        subprocess.run([
            "ffmpeg", "-i", temp_source, "-y",
            "-c:a", "libmp3lame", "-ab", "64k", "-ar", "16000", "-ac", "1", mp3_source
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        
        chunk_pattern = f"{temp_base}_%03d.mp3"
        subprocess.run([
            "ffmpeg", "-i", mp3_source, "-f", "segment", "-segment_time", "600",
            "-c:a", "libmp3lame", "-ab", "64k", "-ar", "16000", "-ac", "1", chunk_pattern
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        
        chunk_files = sorted([f for f in os.listdir(TEMP_DIR) if f.startswith(f"{session_id}_") and f.endswith(".mp3")])
        chunk_paths = [os.path.join(TEMP_DIR, f) for f in chunk_files]
        total_chunks = len(chunk_paths)
        
        full_transcript_lines = []
        transcript_results = {}
        
        def process_chunk(idx, path):
            local_client = Groq(api_key=GROQ_API_KEY)
            return idx, transcribe_chunk(local_client, path)

        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as executor:
            future_to_chunk = {executor.submit(process_chunk, i, p): i for i, p in enumerate(chunk_paths)}
            completed = 0
            for future in concurrent.futures.as_completed(future_to_chunk):
                completed += 1
                idx, result = future.result()
                transcript_results[idx] = result
                
                percent = 30 + int((completed / total_chunks) * 50) 
                yield f"data: {json.dumps({'stage': 'transcribing', 'percent': percent, 'msg': f'Transcribing chunk {completed}/{total_chunks}'})}\n\n"

        full_text_pure = ""
        paragraph_buffer = {"text": "", "start": None, "end": None}
        
        def flush_buffer(buffer, lines_list):
            if buffer["text"]:
                start_str = format_time(buffer["start"])
                end_str = format_time(buffer["end"])
                lines_list.append(f"[{start_str} - {end_str}] {buffer['text']}")
                buffer["text"] = ""
                buffer["start"] = None
                buffer["end"] = None

        for i in range(total_chunks):
            res = transcript_results.get(i)
            if res and hasattr(res, 'segments'):
                offset = i * 600
                for seg in res.segments:
                    start = seg['start'] + offset
                    end = seg['end'] + offset
                    text = seg['text'].strip()
                    if not text: continue
                    
                    full_text_pure += text
                    
                    if paragraph_buffer["start"] is None: paragraph_buffer["start"] = start
                    paragraph_buffer["text"] += text
                    paragraph_buffer["end"] = end
                    
                    if text.endswith(('。', '！', '？', '!', '?', '.')) or len(paragraph_buffer["text"]) > 200:
                        flush_buffer(paragraph_buffer, full_transcript_lines)
        
        flush_buffer(paragraph_buffer, full_transcript_lines)
        transcript_str = "\n".join(full_transcript_lines)
        
        yield f"data: {json.dumps({'stage': 'analyzing', 'percent': 90, 'msg': 'Generating deep insights...'})}\n\n"
        
        summary_json = generate_summary_json(client, transcript_str)
        
        result_payload = {
            "stage": "completed",
            "percent": 100,
            "transcript": transcript_str, 
            "summary": summary_json
        }
        
        # --- Save to DB ---
        try:
            db = SessionLocal()
            title = summary_json.get("title", "New Analysis")
            history_item = HistoryItem(
                user_id=user_id,
                title=title,
                data_json=json.dumps(result_payload)
            )
            db.add(history_item)
            db.commit()
            db.close()
        except Exception as e:
            print(f"Failed to save history: {e}")

        yield f"data: {json.dumps(result_payload)}\n\n"

    except Exception as e:
        yield f"data: {json.dumps({'stage': 'error', 'msg': str(e)})}\n\n"
    finally:
        try:
            if temp_source and os.path.exists(temp_source) and source_type == "url": os.remove(temp_source)
            if os.path.exists(mp3_source): os.remove(mp3_source)
            for p in chunk_paths: 
                if os.path.exists(p): os.remove(p)
        except:
            pass

# --- API Endpoints ---

@app.get("/api/health")
def health():
    return {"status": "ok"}

@app.post("/api/auth/register", response_model=Token)
def register(user: UserCreate, db: Session = Depends(get_db)):
    try:
        # Debug log
        print(f"Registering user: {user.username}, Password len: {len(user.password)}")
        
        db_user = db.query(User).filter(User.username == user.username).first()
        if db_user:
            raise HTTPException(status_code=400, detail="Username already registered")
        
        hashed_password = get_password_hash(user.password)
        db_user = User(username=user.username, hashed_password=hashed_password)
        db.add(db_user)
        db.commit()
        db.refresh(db_user)
        access_token = create_access_token(data={"sub": user.username})
        return {"access_token": access_token, "token_type": "bearer"}
    except Exception as e:
        print(f"REGISTRATION FAILED: {str(e)}")
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Registration failed: {str(e)}")

@app.post("/api/auth/token", response_model=Token)
def login(form_data: OAuth2PasswordRequestForm = Depends(), db: Session = Depends(get_db)):
    user = db.query(User).filter(User.username == form_data.username).first()
    if not user or not verify_password(form_data.password, user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    access_token = create_access_token(data={"sub": user.username})
    return {"access_token": access_token, "token_type": "bearer"}

@app.get("/api/users/me")
def read_users_me(current_user: User = Depends(get_current_user)):
    return {"username": current_user.username, "id": current_user.id}

@app.get("/api/history")
def get_history(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    items = db.query(HistoryItem).filter(HistoryItem.user_id == current_user.id).order_by(HistoryItem.created_at.desc()).all()
    results = []
    for item in items:
        try:
            data = json.loads(item.data_json)
            # data_json stores the streaming payload structure.
            # We want to extract 'summary' and 'transcript' to form PodcastAnalysisResult
            analysis_result = data.get('summary', {})
            if data.get('transcript'):
                analysis_result['transcript'] = data.get('transcript')
            
            results.append({
                "id": item.id,
                "title": item.title,
                "created_at": item.created_at.isoformat(),
                "data": analysis_result
            })
        except:
            pass
    return results

@app.post("/api/chat")
async def chat(
    request: ChatRequest,
    current_user: User = Depends(get_current_user)
):
    try:
        client = Groq(api_key=GROQ_API_KEY)
        
        # Construct context string
        context_str = f"""
        Podcast Title: {request.context.get('title', 'Unknown')}
        Summary: {request.context.get('overview', {}).get('summary', '')}
        Core Conclusions: {json.dumps(request.context.get('coreConclusions', []), ensure_ascii=False)}
        """

        response = client.chat.completions.create(
            model="llama-3.1-8b-instant", # Use a fast model for chat
            messages=[
                {"role": "system", "content": "You are a helpful AI assistant discussing a podcast. Answer the user's questions based on the provided podcast context. Keep answers concise and relevant."},
                {"role": "user", "content": f"Context:\n{context_str}\n\nUser Question: {request.message}"}
            ],
            temperature=0.7,
            max_tokens=1024
        )
        
        return {"response": response.choices[0].message.content}
    except Exception as e:
        print(f"Chat Error: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/analyze/url")
async def analyze_url(
    url: str = Form(...), 
    current_user: User = Depends(get_current_user)
):
    session_id = uuid.uuid4().hex
    return StreamingResponse(
        process_audio_logic("url", user_id=current_user.id, url=url, session_id=session_id),
        media_type="text/event-stream"
    )

@app.post("/api/analyze/file")
async def analyze_file(
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user)
):
    session_id = uuid.uuid4().hex
    file_path = os.path.join(TEMP_DIR, f"{session_id}_{file.filename}")
    
    with open(file_path, "wb") as buffer:
        shutil.copyfileobj(file.file, buffer)
        
    return StreamingResponse(
        process_audio_logic("file", user_id=current_user.id, file_path=file_path, session_id=session_id),
        media_type="text/event-stream"
    )

# --- Static Files (Frontend) ---

@app.get("/")
async def serve_spa():
    if os.path.exists("static/index.html"):
        return FileResponse("static/index.html")
    return {"error": "Frontend not found"}

if os.path.exists("static"):
    app.mount("/", StaticFiles(directory="static", html=True), name="static")
