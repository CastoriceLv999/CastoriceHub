from fastapi import FastAPI, UploadFile, File, HTTPException
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
import os, json, shutil, uuid, asyncio, atexit
from pathlib import Path
from urllib.parse import urlsplit
from dotenv import load_dotenv
from collections import OrderedDict
from typing import Literal
from agent.api import agent_router, conversations_router
from agent.service import Activity, Service
from agent.charts import CHART_TOOL
from agent.files import file_tools, IMAGE_TYPES
from threading import Lock
from agent.desktop import desktop_tools
from agent.local_code import host_code_tool, sandbox_tool
from agent.mcp_bridge import MCPHub
from agent.mcp_install import Installer
from agent.mcp_setup import plan_setup
from agent.custom_mcp import CustomServices
from agent.mcp_tools import mcp_tools
from agent.embedded_browser import default_browser_tool, embedded_browser_tool
from agent.vscode_browser import navigate_vscode, vscode_windows
from agent.web_search import hybrid_web_extract, hybrid_web_search
from agent.local_tools import Passage, VideoTask, VideoTasks, local_tools
from agent.pricing import chat_cost, embedding_cost, image_price, money, video_estimate, video_price
from agent.tools import BUILTIN_TOOLS, ToolError, ToolRegistry
from storage import AgentLog, Database
from configuration import MAX_FOLDERS, Configuration
from identity import AGENT_INSTRUCTIONS, SEARCH_NOTICE, chat_prompt
from settings_api import settings_router
from local_chat import chat_events
import httpx
from datetime import datetime
from decimal import Decimal
import numpy as np
from rank_bm25 import BM25Okapi
import jieba, PyPDF2, pdfplumber, pandas as pd, pytesseract
from docx import Document
from PIL import Image, ImageEnhance, ImageFilter
import dashscope
from dashscope import MultiModalConversation, TextEmbedding, VideoSynthesis

try:
    import cv2
    HAS_CV2 = True
except ImportError:
    HAS_CV2 = False

jieba.setLogLevel(jieba.logging.INFO)
BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")
DATA_DIR = Path(os.environ.get("CASTORICE_DATA_DIR", str(BASE_DIR)))
DATA_DIR.mkdir(parents=True, exist_ok=True)
if DATA_DIR != BASE_DIR:
    load_dotenv(DATA_DIR / ".env")

# ========== DashScope 全局配置 ==========
dashscope.base_http_api_url = "https://dashscope.aliyuncs.com/api/v1"
api_key = os.environ.get("DASHSCOPE_API_KEY", '')
dashscope.api_key = api_key

app = FastAPI(title="Castorice Hub")
configuration = Configuration(DATA_DIR)
hub_service = Service()
hub_service.configuration = configuration
app.add_middleware(Activity, service=hub_service)
SETTINGS_ASSETS = DATA_DIR / 'settings-assets'
SETTINGS_ASSETS.mkdir(exist_ok=True)
app.mount('/settings-assets', StaticFiles(directory=SETTINGS_ASSETS), name='settings-assets')

# ========== 本机访问限制 ==========
# The UI always reaches this API from the same origin (desktop proxy, Vite dev proxy), so no CORS is
# needed. Requests that carry a browser Origin from anywhere else are refused, so websites the user
# visits cannot spend the API key or change settings. Add origins via CASTORICE_ALLOWED_ORIGINS.
LOOPBACK_HOSTS = {'127.0.0.1', 'localhost', '::1'}
ALLOWED_ORIGINS = {'http://127.0.0.1:18573', 'http://localhost:5173', 'http://127.0.0.1:5173'} | {
    origin.strip().rstrip('/') for origin in os.getenv('CASTORICE_ALLOWED_ORIGINS', '').split(',') if origin.strip()}
UNTRUSTED_CONTENT_PATHS = ('/uploads/', '/settings-assets/')

def origin_allowed(origin: str, host: str) -> bool:
    if origin in ALLOWED_ORIGINS:
        return True
    parsed = urlsplit(origin)
    # Same origin is trusted only on a loopback host, which also rejects DNS-rebinding hostnames.
    return parsed.scheme == 'http' and parsed.netloc == host and parsed.hostname in LOOPBACK_HOSTS

@app.middleware('http')
async def local_origin_only(request, call_next):
    origin = request.headers.get('origin')
    if origin and not origin_allowed(origin, request.headers.get('host', '')):
        return JSONResponse({'detail': '仅允许从本机应用访问'}, status_code=403)
    response = await call_next(request)
    if request.url.path.startswith(UNTRUSTED_CONTENT_PATHS):
        # Uploaded files may be HTML/SVG; never let them run as pages on the app's origin.
        response.headers['Content-Security-Policy'] = 'sandbox'
        response.headers['X-Content-Type-Options'] = 'nosniff'
    return response

UPLOAD_DIR = DATA_DIR / "uploads"
UPLOAD_DIR.mkdir(exist_ok=True)
app.mount("/uploads", StaticFiles(directory=UPLOAD_DIR), name="uploads")

# ========== 系统提示配置（可外部化到环境变量或配置文件）==========

DEFAULT_SYSTEM_PROMPTS = {
    "zh-CN": {"base": chat_prompt("zh-CN"), "search_auth": SEARCH_NOTICE["zh-CN"], "rag_prefix": "\n\n【参考资料】\n"},
    "en-US": {"base": chat_prompt("en-US"), "search_auth": SEARCH_NOTICE["en-US"], "rag_prefix": "\n\n[References]\n"},
}

# 支持从环境变量覆盖
def get_system_prompt(lang: str, enable_search: bool = False, rag_context: str = ""):
    prompts = DEFAULT_SYSTEM_PROMPTS.get(lang, DEFAULT_SYSTEM_PROMPTS["zh-CN"])
    system_text = prompts["base"]
    custom_prompt = configuration.value['appearance'].get('system_prompt', '').strip()
    if custom_prompt:
        system_text = custom_prompt

    if enable_search:
        system_text += prompts["search_auth"]

    if rag_context:
        system_text += prompts["rag_prefix"] + rag_context

    return system_text

# ======================== 内存安全配置 ========================
MAX_CACHED_FILES = 15
FILE_INDEX = DATA_DIR / "upload_index.json"
def load_file_store():
    if not FILE_INDEX.exists():
        return {}
    records = json.loads(FILE_INDEX.read_text(encoding="utf-8"))
    result = {}
    for fid, meta in records.items():
        path = (UPLOAD_DIR / meta["stored_name"]).resolve()
        if path.parent == UPLOAD_DIR.resolve() and path.is_file():
            result[fid] = {"filename": meta["filename"], "type": meta["type"], "path": path}
    return result

file_store = load_file_store()

def save_file_store():
    records = {fid: {"filename": meta["filename"], "type": meta["type"], "stored_name": meta["path"].name}
               for fid, meta in file_store.items()}
    temporary = FILE_INDEX.with_suffix(".tmp")
    temporary.write_text(json.dumps(records, ensure_ascii=False), encoding="utf-8")
    temporary.replace(FILE_INDEX)

rag_cache = OrderedDict()
def mcp_enabled(key):
    with configuration.lock:
        return configuration.value['mcp'].get(key) is True and configuration.value['coordination']['offline'] is False


mcp_hub = MCPHub(DATA_DIR, mcp_enabled)
mcp_installer = Installer(mcp_hub, lambda: configuration.value['coordination']['offline'] is False)
custom_mcp = CustomServices(configuration, installer=mcp_installer)
app.include_router(settings_router(configuration, SETTINGS_ASSETS, rag_cache.clear, mcp_hub, custom_mcp, mcp_installer))
# Agent conversations, steps and background tasks (storage/).
agent_log = AgentLog(Database(DATA_DIR / 'castorice.db'))
# Closing the last connection also merges the WAL file back into castorice.db.
atexit.register(agent_log.database.close)


# ==================== Costs and the daily cap ====================
# Agent turns store their own costs. Everything else that costs money is recorded here, so the daily
# cap (Settings → Models) counts it too: document embeddings, chat-page messages, Studio images and videos.
def spent_today() -> Decimal:
    midnight = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    return agent_log.spent_since(midnight.timestamp())


def check_daily_cap(estimate: Decimal | None = None) -> None:
    """Refuses a paid request once today's costs have reached the daily cap, or would pass it with the
    request's `estimate`."""
    cap = Decimal(str(configuration.value['budget'].get('daily_cost_cap') or 0))
    if cap <= 0:
        return
    spent = spent_today()
    if spent >= cap:
        raise HTTPException(429, f'今日费用已达每日上限 {money(cap)} 元，请明天再试，或在设置 → 模型中调整上限')
    if estimate is not None and spent + estimate > cap:
        raise HTTPException(429, f'预计费用 {money(estimate)} 元，加上今日已用的 {money(spent)} 元将超过每日上限 '
                                 f'{money(cap)} 元，因此未发送；可在设置 → 模型中调整上限')


def record_cost(kind: str, amount: Decimal | None, *, model: str | None = None, reference: str | None = None) -> None:
    """A storage error is logged, not raised: the request has been paid for and its answer still counts."""
    if amount is None or (amount <= 0 and reference is None):
        return
    try:
        agent_log.record_cost(kind, amount, model=model, reference=reference)
    except Exception as exc:
        print(f"[Cost Record Error] {type(exc).__name__}: {exc}")


def settle_cost(reference: str, amount: Decimal) -> None:
    try:
        agent_log.settle_cost(reference, amount)
    except Exception as exc:
        print(f"[Cost Record Error] {type(exc).__name__}: {exc}")

EMBEDDING_MODEL = "text-embedding-v3"
EMBEDDING_DIM = 1024
EMBEDDING_BATCH_SIZE = 25
GENERATION_MODEL = os.getenv("CHAT_MODEL", "qwen4-35b-a3b")
IMAGE_MODEL = os.getenv("IMAGE_MODEL", "qwen-image-3.0")
VIDEO_MODEL = os.getenv("VIDEO_MODEL", "wan3.0-video-prime")

# ==================== 视频生成配置 ====================
video_task_cache = {}
VIDEO_MODEL_MAP = dict.fromkeys(("t2v", "i2v", "r2v", "edit"), VIDEO_MODEL)

# ==================== 通用异步迭代器工具 ====================
async def async_iterate_sync_generator(gen):
    """将同步 generator 转换为异步迭代，每次 next() 都 run_in_executor，不阻塞事件循环"""
    loop = asyncio.get_event_loop()

    def _next():
        try:
            return next(gen), False
        except StopIteration:
            return None, True

    while True:
        item, done = await loop.run_in_executor(None, _next)
        if done:
            break
        yield item


# ==================== 视频代理转存 ====================
async def proxy_video_url(original_url: str) -> str:
    if not original_url or original_url.startswith("/uploads/"):
        return original_url or ""
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(original_url, timeout=120, follow_redirects=True)
            if resp.status_code != 200:
                print(f"[Proxy Warning] 下载失败 {resp.status_code}: {original_url}")
                return original_url
            ext = Path(original_url.split('?')[0]).suffix.lower()
            if ext not in [".mp4", ".avi", ".mov", ".mkv", ".webm", ".m4v"]:
                ext = ".mp4"
            local_name = f"video_{uuid.uuid4().hex}{ext}"
            local_path = UPLOAD_DIR / local_name
            with open(local_path, "wb") as f:
                f.write(resp.content)
            print(f"[Proxy OK] 已转存: {original_url} -> /uploads/{local_name}")
            return f"/uploads/{local_name}"
    except Exception as e:
        print(f"[Proxy Error] {type(e).__name__}: {e}")
        return original_url

# ==================== OCR ====================
def preprocess_for_ocr(image_path: Path):
    try:
        pil_img = Image.open(image_path)
        if HAS_CV2:
            img = np.array(pil_img)
            if img.shape[-1] == 4:
                img = cv2.cvtColor(img, cv2.COLOR_RGBA2BGR)
            elif len(img.shape) == 3:
                img = cv2.cvtColor(img, cv2.COLOR_RGB2BGR)
            gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if len(img.shape) == 3 else img
            binary = cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, 11, 2)
            denoised = cv2.fastNlMeansDenoising(binary, None, 30, 7, 21)
            return Image.fromarray(denoised)
        else:
            img = pil_img.convert('L')
            img = ImageEnhance.Contrast(img).enhance(2.0).filter(ImageFilter.SHARPEN)
            img = img.point(lambda x: 0 if x < 128 else 255, '1')
            return img.convert('L')
    except Exception as e:
        print(f"[OCR Preprocess Error] {image_path.name}: {e}")
        return Image.open(image_path).convert('L')

def ocr_image(file_path: Path):
    try:
        img = preprocess_for_ocr(file_path)
        return pytesseract.image_to_string(img, config=r'--oem 3 --psm 6 -l chi_sim+eng', timeout=30).strip()
    except Exception as e:
        print(f"[Tesseract OCR Error] {file_path.name}: {e}")
        return ""

# ==================== 文档解析 ====================
def extract_pdf_pages(file_path: Path) -> list[tuple[int, str]]:
    """A PDF's text page by page as (page number from 1, text), leaving out pages without text."""
    try:
        with pdfplumber.open(file_path) as pdf:
            pages = [page.extract_text() for page in pdf.pages]
    except Exception as e:
        print(f"[pdfplumber fallback] {e}")
        try:
            pages = [page.extract_text() for page in PyPDF2.PdfReader(file_path).pages]
        except Exception as e:
            print(f"[Parse Error] .pdf: {e}")
            return []
    return [(number, text) for number, text in enumerate(pages, 1) if text and text.strip()]

_pdf_render_lock = Lock()


def extract_agent_file(file_path: Path, ext: str) -> str:
    """Read-only file tool only. Keep uploads and indexing independent of local OCR."""
    if ext in IMAGE_TYPES:
        with Image.open(file_path) as image:
            if image.width * image.height > 24_000_000:
                return ''
        return ocr_image(file_path)
    if ext != '.pdf':
        return extract_document_text(file_path, ext)
    try:
        with pdfplumber.open(file_path) as pdf:
            pages = [page.extract_text() or '' for page in pdf.pages]
            scans = [i for i, body in enumerate(pages) if not body.strip()]
            if len(scans) > 5:
                # Avoid passing an incomplete transcript off as a successful read.
                return ''
            for i in scans:
                page = pdf.pages[i]
                resolution = min(180, 2200 * 72 / max(page.width, page.height))
                # PDFium rendering is process-wide and must not overlap across workers.
                with _pdf_render_lock:
                    image = page.to_image(resolution=resolution).original
                pages[i] = pytesseract.image_to_string(image, lang='chi_sim+eng', timeout=18).strip()
                if not pages[i]:
                    return ''
            return '\n'.join(pages)
    except Exception:
        # A parser fallback is safe only if every page has readable text.
        try:
            pages = [p.extract_text() or '' for p in PyPDF2.PdfReader(file_path).pages]
            return '\n'.join(pages) if all(p.strip() for p in pages) else ''
        except Exception:
            return ''


def extract_document_text(file_path: Path, ext: str):
    ext = ext.lower()
    try:
        if ext == ".pdf":
            return "".join(text + "\n" for _, text in extract_pdf_pages(file_path))
        elif ext == ".docx":
            return "\n".join(p.text for p in Document(file_path).paragraphs if p.text.strip())
        elif ext == ".csv":
            return pd.read_csv(file_path, encoding="utf-8", low_memory=False).to_string(index=False)
        elif ext in (".xlsx", ".xls"):
            return pd.read_excel(file_path).to_string(index=False)
        else:
            with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
                return f.read()
    except Exception as e:
        print(f"[Parse Error] {ext}: {e}")
        return ""

# ==================== 中文语义分割 ====================
class ChineseTextSplitter:
    def __init__(self, chunk_size=512, chunk_overlap=100):
        self.chunk_size = chunk_size
        self.chunk_overlap = chunk_overlap
        self.seps = ["\n\n", "\n", "。", "！", "？", "；", "，", " ", ""]

    def split_text(self, text: str) -> list[str]:
        if not text:
            return []
        chunks = self._recursive_split(text, self.seps)
        return self._apply_overlap(chunks)

    def _recursive_split(self, text: str, seps: list[str]) -> list[str]:
        if len(text) <= self.chunk_size:
            return [text]
        if not seps:
            step = max(self.chunk_size - self.chunk_overlap, 1)
            return [text[i:i + self.chunk_size] for i in range(0, len(text), step)]
        sep = seps[0]
        next_seps = seps[1:] if len(seps) > 1 else []
        splits = text.split(sep) if sep else list(text)
        final, current = [], ""
        for i, s in enumerate(splits):
            piece = (s + sep) if sep and i < len(splits) - 1 else s
            if len(current) + len(piece) <= self.chunk_size:
                current += piece
            else:
                if current.strip():
                    final.extend(self._recursive_split(current, next_seps))
                if len(piece) > self.chunk_size:
                    final.extend(self._recursive_split(piece, next_seps))
                    current = ""
                else:
                    current = piece
        if current.strip():
            final.extend(self._recursive_split(current, next_seps))
        return final

    def _apply_overlap(self, splits: list[str]) -> list[str]:
        if not splits:
            return []
        merged = [splits[0]]
        for i in range(1, len(splits)):
            prev, curr = merged[-1], splits[i]
            if self.chunk_overlap > 0 and len(prev) > self.chunk_overlap:
                candidate = prev[-self.chunk_overlap:] + curr
                if len(candidate) <= self.chunk_size:
                    merged.append(candidate)
                    continue
            merged.append(curr)
        return [m.strip() for m in merged if len(m.strip()) > 10]

splitter = ChineseTextSplitter()

def _safe_getattr(obj, key, default=None):
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    try:
        return getattr(obj, key, default)
    except (AttributeError, KeyError):
        return default

def _extract_embeddings_safe(resp):
    try:
        output = _safe_getattr(resp, 'output')
        if output is None:
            print("[Embedding Extract] resp.output is None")
            return None
        if isinstance(output, dict):
            embeddings = output.get('embeddings', [])
            if not isinstance(embeddings, list):
                print(f"[Embedding Extract] output.embeddings is not list: {type(embeddings)}")
                return None
            return np.array([e.get('embedding', [0.0] * EMBEDDING_DIM) for e in embeddings], np.float32)
        embeddings = getattr(output, 'embeddings', None)
        if embeddings is None:
            print("[Embedding Extract] output.embeddings is None")
            return None
        if not isinstance(embeddings, (list, tuple)):
            print(f"[Embedding Extract] output.embeddings is not list: {type(embeddings)}")
            return None
        return np.array([e.embedding for e in embeddings], np.float32)
    except Exception as e:
        print(f"[Embedding Extract Error] {type(e).__name__}: {e}")
        return None

def _get_embeddings_batch(texts: list[str], route):
    """One embedding request: (vectors, the input tokens the provider reported or 0), or None if it failed."""
    if not texts:
        return np.array([]).reshape(0, EMBEDDING_DIM), 0
    try:
        if route['provider'] != 'dashscope':
            with httpx.Client(timeout=180, trust_env=False) as client:
                if route['provider'] == 'ollama':
                    response = client.post(route['base_url'] + '/api/embed', json={'model': route['model'], 'input': texts})
                    response.raise_for_status()
                    return np.asarray(response.json()['embeddings'], dtype=np.float32), 0
                response = client.post(route['base_url'] + '/embeddings', json={'model': route['model'], 'input': texts}, headers={'Authorization': 'Bearer ' + route['api_key']})
                response.raise_for_status()
                data = response.json()
                tokens = (data.get('usage') or {}).get('total_tokens') or 0
                return np.asarray([x['embedding'] for x in sorted(data['data'], key=lambda x: x['index'])], dtype=np.float32), tokens
        resp = TextEmbedding.call(model=route['model'], input=texts, api_key=route['api_key'])
        status_code = _safe_getattr(resp, 'status_code', 200)
        if status_code != 200:
            code = _safe_getattr(resp, 'code', 'Unknown')
            msg = _safe_getattr(resp, 'message', 'No message')
            print(f"[Embedding API Error] {code}: {msg}")
            return None
        result = _extract_embeddings_safe(resp)
        if result is not None and len(result) == len(texts):
            return result, _safe_getattr(_safe_getattr(resp, 'usage'), 'total_tokens', 0) or 0
        print(f"[Embedding Error] 返回维度不匹配: 期望 {len(texts)}, 实际 {len(result) if result is not None else None}")
        return None
    except Exception as e:
        print(f"[Embedding Error] {type(e).__name__}: {e}")
        return None

def _extract_reasoning_safe(message):
    """安全提取 reasoning_content，处理各种异常格式"""
    reasoning_content = _safe_getattr(message, 'reasoning_content', None)
    if not reasoning_content:
        return ''

    # 处理列表/数组格式
    if isinstance(reasoning_content, list):
        # 过滤空字符串和 None
        parts = [str(p).strip() for p in reasoning_content if p is not None and str(p).strip()]
        return '\n'.join(parts)

    # 处理字符串格式
    result = str(reasoning_content).strip()

    # 过滤掉纯占位符格式（如 []、()、{} 等空结构）
    if result in ('[]', '()', '{}', '[ ]', '( )', '{ }', ''):
        return ''

    return result

def get_embeddings(texts: list[str], spend=None) -> np.ndarray:
    """What each request costs goes to `spend(amount)` (an agent turn's), or else to the cost records."""
    if not texts:
        return np.array([]).reshape(0, EMBEDDING_DIM)
    route = configuration.runtime('embedding')
    all_embeddings = []
    for i in range(0, len(texts), EMBEDDING_BATCH_SIZE):
        batch = texts[i:i + EMBEDDING_BATCH_SIZE]
        result = _get_embeddings_batch(batch, route)
        if result is None:
            raise HTTPException(502, '嵌入模型请求失败，请检查文档检索连接；不会自动转云端')
        batch_vec, tokens = result
        if route['provider'] != 'ollama':
            # Without a reported count, one token per character: about right for Chinese, high for English.
            cost = embedding_cost(route['model'], tokens or sum(len(text) for text in batch))
            if cost and spend is not None:
                spend(cost)
            elif cost:
                record_cost('embedding', cost, model=route['model'])
        all_embeddings.append(batch_vec)
    return np.vstack(all_embeddings)

# ==================== OSS 临时文件上传 ====================
async def upload_to_dashscope_oss(file_path: Path, model_name: str) -> str:
    async with httpx.AsyncClient() as client:
        resp = await client.get(
            "https://dashscope.aliyuncs.com/api/v1/uploads",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            params={"action": "getPolicy", "model": model_name},
            timeout=30
        )
        if resp.status_code != 200:
            raise HTTPException(502, f"get policy failed: {resp.text}")
        policy_data = resp.json()["data"]
        file_name = file_path.name
        key = f"{policy_data['upload_dir']}/{file_name}"
        async with httpx.AsyncClient() as client:
            with open(file_path, "rb") as f:
                files = {
                    'OSSAccessKeyId': (None, policy_data['oss_access_key_id']),
                    'Signature': (None, policy_data['signature']),
                    'policy': (None, policy_data['policy']),
                    'x-oss-object-acl': (None, policy_data['x_oss_object_acl']),
                    'x-oss-forbid-overwrite': (None, policy_data['x_oss_forbid_overwrite']),
                    'key': (None, key),
                    'success_action_status': (None, '200'),
                    'file': (file_name, f)
                }
                resp = await client.post(policy_data['upload_host'], files=files, timeout=120)
                if resp.status_code != 200:
                    raise HTTPException(502, f"OSS upload failed: {resp.text}")
        return f"oss://{key}"

def cosine_similarity(q_vec: np.ndarray, doc_vecs: np.ndarray) -> np.ndarray:
    if doc_vecs.shape[0] == 0:
        return np.array([])
    dot = np.dot(doc_vecs, q_vec)
    return dot / (np.linalg.norm(q_vec) + 1e-9) / (np.linalg.norm(doc_vecs, axis=1) + 1e-9)

# ==================== RAG ====================
def build_rag_for_file(fid: str, spend=None):
    signature = json.dumps(configuration.value['modules']['embedding'], sort_keys=True)
    if fid in rag_cache and rag_cache[fid].get('embedding_signature') == signature:
        rag_cache.move_to_end(fid)
        return rag_cache[fid]
    if fid not in file_store:
        return None
    meta = file_store[fid]
    # A PDF is split page by page: no passage spans two pages, so a citation opens the passage's page.
    pieces = [(page, chunk) for page, text in document_sections(meta) for chunk in splitter.split_text(text)]
    if not pieces:
        return None
    pages, chunks = [page for page, _ in pieces], [chunk for _, chunk in pieces]
    vecs = get_embeddings(chunks, spend)
    tokens = [list(jieba.cut_for_search(c)) for c in chunks]
    bm25 = BM25Okapi(tokens)
    rag = {"chunks": chunks, "pages": pages, "vecs": vecs, "bm25": bm25, "fname": meta["filename"],
           'embedding_signature': signature}
    rag_cache[fid] = rag
    rag_cache.move_to_end(fid)
    if len(rag_cache) > MAX_CACHED_FILES:
        removed = rag_cache.popitem(last=False)
        print(f"[自动释放内存] 移除文件: {removed[0]}")
    return rag

def document_sections(meta) -> list[tuple[int | None, str]]:
    """An uploaded file's text for the search index as (page, text); only PDFs have pages."""
    if meta["type"] == "image":
        return [(None, ocr_image(meta["path"]))]
    ext = Path(meta["filename"]).suffix.lower()
    if ext == ".pdf":
        return extract_pdf_pages(meta["path"])
    return [(None, extract_document_text(meta["path"], ext))]

def retrieve_passages(query: str, fids: list[str], top_k: int = 4, spend=None):
    """Hybrid retrieval: dense and BM25 rankings merged by reciprocal rank fusion (k = 60). Each hit
    has the PDF page of its passage, or None. `spend` as in get_embeddings()."""
    indexes = [(fid, build_rag_for_file(fid, spend)) for fid in fids if fid in file_store]
    indexes = [(fid, rag) for fid, rag in indexes if rag and rag["chunks"]]
    if not indexes:
        return []
    q_vec = get_embeddings([query], spend)[0]
    q_tokens = list(jieba.cut_for_search(query))
    k = 60
    all_results = []
    for fid, rag in indexes:
        chunks, vecs, bm25 = rag["chunks"], rag["vecs"], rag["bm25"]
        pages = rag.get("pages") or [None] * len(chunks)
        dense = cosine_similarity(q_vec, vecs)
        sparse = bm25.get_scores(q_tokens)
        dense_order = np.argsort(-dense)
        sparse_order = np.argsort(-sparse)
        dense_rank = {idx: r for r, idx in enumerate(dense_order)}
        sparse_rank = {idx: r for r, idx in enumerate(sparse_order)}
        for i in range(len(chunks)):
            score = 1.0 / (k + dense_rank[i] + 1) + 1.0 / (k + sparse_rank[i] + 1)
            all_results.append({"score": score, "fid": fid, "fname": rag["fname"], "chunk": chunks[i], "page": pages[i]})
    all_results.sort(key=lambda x: x["score"], reverse=True)
    return all_results[:top_k]

def retrieve(query: str, fids: list[str], top_k: int = 4):
    return [(hit["score"], hit["fname"], hit["chunk"]) for hit in retrieve_passages(query, fids, top_k)]

# ==================== 请求结构 ====================
class ChatRequest(BaseModel):
    messages: list
    thinking: bool = False
    files: list[str] = Field(default_factory=list)
    image_mode: Literal["auto", "ocr", "vision"] = "auto"
    enable_search: bool = False  # ← 新增：联网搜索开关
    connection: str | None = None
    model: str | None = None

# ==================== 构建 DashScope 原生消息 ====================
async def build_messages(req: ChatRequest):
    print(f"[DEBUG] req.files = {req.files}")
    img_fids, text_fids, video_fids = [], [], []
    for fid in req.files:
        if fid not in file_store or not file_store[fid]["path"].is_file():
            raise HTTPException(404, "附件不存在，请重新上传")
        meta = file_store[fid]
        ftype = meta["type"]
        if ftype == "image":
            img_fids.append(fid)
        elif ftype == "video":
            video_fids.append(fid)
        else:
            text_fids.append(fid)
    query = ""
    for m in reversed(req.messages):
        if m.get("role") == "user" and isinstance(m.get("content"), str):
            query = m["content"]
            break
    rag_context = ""
    ocr_context = []
    if req.image_mode == "ocr":
        for fid in img_fids:
            text = await asyncio.to_thread(ocr_image, file_store[fid]["path"])
            if not text:
                raise HTTPException(422, "OCR 未识别到文字，请检查图片或切换视觉理解模式")
            ocr_context.append(text)
        img_fids = []
    if text_fids and query:
        hits = await asyncio.to_thread(retrieve, query, text_fids)
        if hits:
            rag_context = "\n---\n".join([f"【{fn}】{ch}" for _, fn, ch in hits])
    if ocr_context:
        rag_context += "\n【图片文字】\n" + "\n".join(ocr_context)
    ds_messages = []
    lang = "zh-CN"
    for m in req.messages:
        if m.get("role") == "system" and isinstance(m.get("content"), str):
            if "English" in m["content"]:
                lang = "en-US"
                break
    system_text = get_system_prompt(
        lang=lang,
        enable_search=req.enable_search,
        rag_context=rag_context
    )
    ds_messages.append({"role": "system", "content": [{"text": system_text}]})
    user_msgs = [m for m in req.messages if m.get("role") == "user"]
    last_user = user_msgs[-1] if user_msgs else None
    for m in req.messages:
        role = m.get("role")
        if role not in ("user", "assistant"):
            continue
        content = m.get("content", "")
        if not isinstance(content, str):
            content = ""
        if role == "user":
            is_last = (m is last_user)
            if is_last and (img_fids or video_fids):
                content_list = [{"text": content}]
                for fid in img_fids:
                    abs_path = str(file_store[fid]["path"].resolve())
                    content_list.append({"image": f"file://{abs_path}"})
                for fid in video_fids:
                    abs_path = str(file_store[fid]["path"].resolve())
                    content_list.append({"video": f"file://{abs_path}", "fps": 2})
                ds_messages.append({"role": "user", "content": content_list})
            else:
                ds_messages.append({"role": "user", "content": [{"text": content}]})
        elif role == "assistant":
            ds_messages.append({"role": "assistant", "content": [{"text": content}]})
    return ds_messages

# ==================== Chat-page costs ====================
def _searched(response) -> bool:
    """Whether a generation response shows web search results."""
    return bool(_safe_getattr(_safe_getattr(_safe_getattr(response, 'output'), 'search_info'), 'search_results'))


def _chat_cost(model, usage, searched=False):
    """What a chat-page message cost, from the usage DashScope reported with it: tokens, and the web searches
    it lists (one, if the answer shows search results without a count)."""
    if usage is None:
        return None
    search = _safe_getattr(_safe_getattr(usage, 'plugins'), 'search')
    searches = int(_safe_getattr(search, 'count', 0) or 0) or int(searched)
    return chat_cost(model, int(_safe_getattr(usage, 'input_tokens', 0) or 0), int(_safe_getattr(usage, 'output_tokens', 0) or 0),
                     searches, _safe_getattr(search, 'strategy'))


# ==================== 流式适配器（Chat 模块使用）====================
async def dashscope_stream_adapter(response_generator, enable_thinking: bool = False, on_usage=None):
    """`on_usage(usage, searched)` gets the usage of the last chunk (the whole answer so far) when the
    stream ends, also when the page goes away first."""
    loop = asyncio.get_event_loop()

    def _next(gen):
        try:
            return next(gen), False
        except StopIteration:
            return None, True

    usage, searched = None, False
    try:
        while True:
            item, done = await loop.run_in_executor(None, _next, response_generator)
            if done:
                break

            status_code = _safe_getattr(item, 'status_code', 200)
            if status_code != 200:
                err_msg = _safe_getattr(item, 'message', 'Unknown streaming error')
                yield sse({"error": f"API Error: {err_msg}"})
                return
            usage = _safe_getattr(item, 'usage') or usage
            searched = searched or _searched(item)

            try:
                output = item.output
                if not output or not output.choices:
                    continue

                choice = output.choices[0]
                if isinstance(choice, dict):
                    message = choice.get('message', {})
                else:
                    message = getattr(choice, 'message', None) or {}

                if not message:
                    continue

                content_list = _safe_getattr(message, 'content', None)
                if isinstance(content_list, list):
                    text = "".join(c.get("text", "") for c in content_list if isinstance(c, dict))
                else:
                    text = str(content_list) if content_list is not None else ""

                payload = {}
                if text and text.strip():
                    payload["content"] = text

                # ========== 修复：使用安全的 reasoning 提取，过滤空值 ==========
                if enable_thinking:
                    reasoning = _extract_reasoning_safe(message)
                    if reasoning:  # 只有非空才发送
                        payload["reasoning"] = reasoning
                # ============================================================

                if payload:
                    yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

            except (AttributeError, IndexError, KeyError) as e:
                print(f"[Stream Parse Warning] {e}")
                continue

        yield "data: [DONE]\n\n"
    finally:
        if on_usage is not None and usage is not None:
            on_usage(usage, searched)

# ==================== 图像生成 ====================
class ImageGenRequest(BaseModel):
    prompt: str
    files: list[str] = Field(default_factory=list)
    size: str = "1024*1024"
    n: int = Field(default=1, ge=1, le=6)
    watermark: bool = False
    negative_prompt: str = " "
    prompt_extend: bool = True

# ==================== 视频生成请求模型 ====================
class VideoGenRequest(BaseModel):
    prompt: str = ""
    files: list[str] = Field(default_factory=list)
    resolution: Literal["480P", "720P", "1080P"] = "1080P"
    ratio: Literal["adaptive", "16:9", "9:16", "1:1", "4:3", "3:4", "21:9"] = "16:9"
    duration: int = Field(default=5, ge=-1, le=30)
    watermark: bool = True
    seed: int | None = Field(default=None, ge=-1, le=2147483647)
    prompt_extend: bool = True
    audio: bool = True

def infer_video_mode(files_meta: list[dict]) -> str:
    images = [f for f in files_meta if f["type"] == "image"]
    videos = [f for f in files_meta if f["type"] == "video"]
    if videos:
        return "edit"
    elif len(images) == 1:
        return "i2v"
    elif len(images) >= 2:
        return "r2v"
    else:
        return "t2v"

@app.post("/api/generate/image")
async def generate_image(req: ImageGenRequest):
    route = configuration.runtime('image')
    if not req.prompt.strip():
        raise HTTPException(400, "提示词不能为空")
    if len(req.files) > 3:
        raise HTTPException(400, "参考图最多 3 张")
    price = image_price(route['model'])
    check_daily_cap(price * req.n if price is not None else None)
    content = []
    for fid in req.files:
        if fid not in file_store:
            raise HTTPException(404, f"文件不存在: {fid}")
        meta = file_store[fid]
        if meta["type"] != "image":
            raise HTTPException(400, f"仅支持图片参考文件: {meta['filename']}")
        abs_path = str(meta["path"].resolve())
        content.append({"image": f"file://{abs_path}"})
    content.append({"text": req.prompt.strip()})
    messages = [{"role": "user", "content": content}]
    try:
        response = await asyncio.to_thread(MultiModalConversation.call,
            model=route['model'], api_key=route['api_key'],
            messages=messages,
            stream=False,
            n=req.n,
            watermark=req.watermark,
            negative_prompt=req.negative_prompt,
            prompt_extend=req.prompt_extend,
            size=req.size,
        )
        status_code = _safe_getattr(response, 'status_code', 200)
        if status_code != 200:
            code = _safe_getattr(response, 'code', 'Unknown')
            msg = _safe_getattr(response, 'message', 'No message')
            raise HTTPException(502, f"DashScope error {code}: {msg}")
        output = _safe_getattr(response, 'output', None)
        if not output or not output.choices:
            raise HTTPException(502, "模型未返回有效结果")
        message = output.choices[0].message
        contents = message.content if message else []
        image_urls = []
        if isinstance(contents, list):
            for c in contents:
                if isinstance(c, dict) and 'image' in c:
                    image_urls.append(c['image'])
        if not image_urls:
            raise HTTPException(502, "模型未返回图片")
        if price is not None:
            record_cost('image', price * len(image_urls), model=route['model'])
        return {"success": True, "urls": image_urls, "count": len(image_urls)}
    except HTTPException:
        raise
    except Exception as e:
        print(f"[ImageGen Error] {type(e).__name__}: {e}")
        raise HTTPException(500, str(e))

# ==================== API 路由 ====================
@app.post("/api/upload")
async def upload(file: UploadFile = File(...)):
    max_size = 100 * 1024 * 1024
    size = 0
    while chunk := await file.read(1024 * 1024):
        size += len(chunk)
        if size > max_size:
            raise HTTPException(400, "文件最大100MB")
    await file.seek(0)
    fid = str(uuid.uuid4())
    ext = Path(file.filename).suffix.lower()
    path = (UPLOAD_DIR / f"{fid}{ext}").resolve()
    with open(path, "wb") as f:
        shutil.copyfileobj(file.file, f)
    is_img = ext in [".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"]
    is_video = ext in [".mp4", ".avi", ".mov", ".mkv", ".webm"]
    file_store[fid] = {
        "filename": file.filename,
        "type": "image" if is_img else ("video" if is_video else "text"),
        "path": path,
    }
    save_file_store()
    return {
        "file_id": fid,
        "filename": file.filename,
        "type": "image" if is_img else ("video" if is_video else "text"),
        "url": f"/uploads/{fid}{ext}",
    }

# ==================== 视频生成路由 ====================
@app.post("/api/generate/video")
async def generate_video(req: VideoGenRequest):
    route = configuration.runtime('video')
    if req.duration in (0, 1):
        raise HTTPException(400, "视频时长须为 2–30 秒或智能时长 -1")
    media_list = []
    video_files, image_files = [], []
    for fid in req.files:
        if fid not in file_store:
            raise HTTPException(404, f"文件不存在: {fid}")
        meta = file_store[fid]
        ftype = meta["type"]
        abs_path = str(meta["path"].resolve())
        if ftype == "video":
            video_files.append(abs_path)
        elif ftype == "image":
            image_files.append(abs_path)
    estimate = video_estimate(route['model'], req.resolution, req.duration)
    check_daily_cap(estimate)
    mode = infer_video_mode_from_files(video_files, image_files)
    if mode == "edit" and video_files:
        media_list.append({"type": "reference_video", "url": f"file://{video_files[0]}"})
        for img_path in image_files[:4]:
            media_list.append({"type": "reference_image", "url": f"file://{img_path}"})
    elif mode == "i2v" and image_files:
        media_list.append({"type": "first_frame", "url": f"file://{image_files[0]}"})
    elif mode == "r2v" and image_files:
        for img_path in image_files[:9]:
            media_list.append({"type": "reference_image", "url": f"file://{img_path}"})
    try:
        call_kwargs = {
            "model": route['model'],
            "api_key": route['api_key'],
            "prompt": req.prompt.strip(),
            "resolution": req.resolution,
            "ratio": req.ratio,
            "duration": req.duration,
            "watermark": req.watermark,
            "prompt_extend": req.prompt_extend,
        }
        call_kwargs["audio"] = req.audio
        if req.seed is not None:
            call_kwargs["seed"] = req.seed
        if media_list:
            call_kwargs["media"] = media_list
        rsp = await asyncio.to_thread(VideoSynthesis.async_call, **call_kwargs)
        status_code = _safe_getattr(rsp, 'status_code', 200)
        if status_code != 200:
            code = _safe_getattr(rsp, 'code', 'Unknown')
            msg = _safe_getattr(rsp, 'message', 'No message')
            raise HTTPException(502, f"DashScope error {code}: {msg}")
        output = _safe_getattr(rsp, 'output', None)
        if not output:
            raise HTTPException(502, "模型未返回任务信息")
        task_id = getattr(output, 'task_id', None)
        if not task_id:
            raise HTTPException(502, "模型未返回 task_id")
        # Counted as estimated now, in case the page is closed before the video is ready; query_task() settles it.
        record_cost('video', estimate, model=route['model'], reference=task_id)
        video_task_cache[task_id] = {
            "price": video_price(route['model'], req.resolution),
            "status": "PENDING",
            "result": {"videos": []},
            "created_at": datetime.now().isoformat(),
            "mode": mode,
            "prompt": req.prompt.strip(),
            "rsp": rsp,
            "api_key": route['api_key']
        }
        return {"success": True, "task_id": task_id, "status": "PENDING", "inferred_mode": mode}
    except HTTPException:
        raise
    except Exception as e:
        print(f"[VideoGen Error] {type(e).__name__}: {e}")
        raise HTTPException(500, str(e))

def infer_video_mode_from_files(video_files: list, image_files: list) -> str:
    if video_files:
        return "edit"
    elif len(image_files) == 1:
        return "i2v"
    elif len(image_files) >= 2:
        return "r2v"
    else:
        return "t2v"

@app.get("/api/tasks/{task_id}")
async def query_task(task_id: str):
    cached = video_task_cache.get(task_id)
    if not cached:
        return {"task_id": task_id, "status": "FAILED", "error": "任务不存在或已过期"}
    try:
        if cached["status"] == "SUCCEEDED":
            return {"task_id": task_id, "status": "SUCCEEDED", "result": cached["result"]}
        rsp = cached["rsp"]
        status = await asyncio.to_thread(VideoSynthesis.fetch, task=rsp, api_key=cached.get('api_key', api_key))
        status_code = _safe_getattr(status, 'status_code', 200)
        if status_code != 200:
            code = _safe_getattr(status, 'code', 'Unknown')
            msg = _safe_getattr(status, 'message', 'No message')
            print(f"[Task Fetch Error] {code}: {msg}")
            return {"task_id": task_id, "status": "FAILED", "error": f"DashScope fetch error {code}: {msg}"}
        output = _safe_getattr(status, 'output', None)
        if not output:
            return {"task_id": task_id, "status": "PENDING", "progress": 5}
        task_status = getattr(output, 'task_status', 'PENDING')
        cached["status"] = task_status
        if task_status == 'SUCCEEDED':
            seconds = _video_seconds(status)
            if seconds and cached.get("price") is not None:
                settle_cost(task_id, cached["price"] * Decimal(str(seconds)))
            result = status
            result_output = _safe_getattr(result, 'output', None)
            raw_videos = []
            if result_output:
                video_url = getattr(result_output, 'video_url', None)
                if video_url:
                    raw_videos.append(video_url)
            videos = [await proxy_video_url(url) for url in raw_videos]
            cached["result"]["videos"] = videos
            cached["status"] = "SUCCEEDED"
            return {"task_id": task_id, "status": "SUCCEEDED", "result": {"videos": videos}}
        elif task_status == 'FAILED':
            error_msg = getattr(output, 'message', 'Unknown error')
            cached["status"] = "FAILED"
            settle_cost(task_id, Decimal(0))  # A failed video is not billed.
            return {"task_id": task_id, "status": "FAILED", "error": error_msg}
        else:
            progress = estimate_progress(task_status)
            return {"task_id": task_id, "status": task_status, "progress": progress}
    except Exception as e:
        print(f"[Task Query Error] {type(e).__name__}: {e}")
        raise HTTPException(502, f"任务查询失败: {e}")

def _video_seconds(response) -> float | None:
    """How long the finished video is, if DashScope says so in the task's usage."""
    usage = _safe_getattr(response, 'usage')
    for key in ('output_video_duration', 'video_duration', 'duration'):
        value = _safe_getattr(usage, key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            return float(value)
    return None

def estimate_progress(task_status: str) -> int:
    progress_map = {
        "PENDING": 5, "RUNNING": 30, "SUCCEEDED": 100,
        "FAILED": 0, "CANCELLED": 0
    }
    if "WAIT" in task_status.upper():
        return 10
    elif "PROCESS" in task_status.upper():
        return 50
    elif "GENERATE" in task_status.upper():
        return 70
    elif "RENDER" in task_status.upper():
        return 85
    return progress_map.get(task_status, 20)

def chat_route(req):
    module = 'chat'
    kinds = [file_store[fid]['type'] for fid in req.files if fid in file_store]
    if 'image' in kinds and req.image_mode != 'ocr':
        module = 'vision'
    elif any(kind not in ('image', 'video') for kind in kinds):
        module = 'document'
    route = configuration.runtime(module)
    if req.connection:
        route = {**configuration.connection(req.connection), 'model': req.model or route['model']}
    elif req.model:
        route['model'] = req.model
    if not isinstance(route['model'], str) or not route['model'].strip() or len(route['model']) > 160:
        raise HTTPException(400, '模型名称无效')
    if route['provider'] != 'ollama' and not route['api_key']:
        raise HTTPException(400, '请在设置的连接与 API 中配置密钥，或切换本机 Ollama')
    if route['provider'] == 'modelbest':
        from providers.modelbest import VISION
        if route['model'] not in VISION:
            raise HTTPException(400, '请选择面壁 MiniCPM-V 4.7 视觉模型')
        if any(kind not in ('image', 'video') for kind in kinds) and configuration.runtime('embedding')['provider'] == 'dashscope':
            raise HTTPException(400, '文档检索当前使用百炼。请先切换为本地嵌入模型，避免产生百炼费用。')
    # DashScope answers, and DashScope embeddings for attached documents, count toward the daily cap.
    documents = any(kind not in ('image', 'video') for kind in kinds)
    if route['provider'] == 'dashscope' or (documents and configuration.runtime('embedding')['provider'] == 'dashscope'):
        check_daily_cap()
    return route

@app.post("/api/chat")
async def chat(req: ChatRequest):
    try:
        route = chat_route(req)
        messages = await build_messages(req)
        if route['provider'] != 'dashscope':
            result = {'content': '', 'reasoning': ''}
            async for event in chat_events(route, messages, req.thinking, req.enable_search):
                for key in result:
                    result[key] += event.get(key, '')
            return result

        # ========== 修复：根据 thinking 参数控制 enable_thinking ==========
        extra = {}
        extra["enable_thinking"] = req.thinking
        # =================================================================
        extra["enable_search"] = req.enable_search
        response = await asyncio.to_thread(MultiModalConversation.call,
            model=route['model'], api_key=route['api_key'],
            messages=messages,
            result_format='message',
            **extra  # ← 新增：传入 thinking 控制参数
        )

        status_code = _safe_getattr(response, 'status_code', 200)
        if status_code != 200:
            code = _safe_getattr(response, 'code', 'Unknown')
            msg = _safe_getattr(response, 'message', 'No message')
            raise HTTPException(502, f"DashScope error {code}: {msg}")
        record_cost('chat', _chat_cost(route['model'], _safe_getattr(response, 'usage'), _searched(response)), model=route['model'])

        output = response.output
        if output and output.choices:
            message = output.choices[0].message
            content_list = message.content
            if isinstance(content_list, list):
                text = "".join(c.get("text", "") for c in content_list if isinstance(c, dict))
            else:
                text = str(content_list)

            # ========== 修复：关闭思考时不返回 reasoning ==========
            reasoning = ''
            if req.thinking:  # ← 只在开启思考时提取 reasoning
                reasoning = getattr(message, 'reasoning_content', '') or ''
            # =====================================================

            if not text:
                raise HTTPException(502, "模型未返回回答")
            return {"content": text, "reasoning": reasoning}

        raise HTTPException(502, "模型未返回有效结果")

    except HTTPException:
        raise
    except Exception as e:
        print(f"[Chat Error] {e}")
        raise HTTPException(500, str(e))

@app.post("/api/chat/stream")
async def chat_stream(req: ChatRequest):
    route = chat_route(req)
    messages = await build_messages(req)
    if route['provider'] != 'dashscope':
        async def local_stream():
            try:
                async for event in chat_events(route, messages, req.thinking, req.enable_search):
                    yield sse(event)
            except Exception as exc:
                yield sse({'error': getattr(exc, 'detail', '连接失败，请检查本地服务或模型配置')})
            yield 'data: [DONE]\n\n'
        return StreamingResponse(local_stream(), media_type='text/event-stream')
    def sync_stream():
        extra = {}
        extra["enable_thinking"] = req.thinking
        extra["enable_search"] = req.enable_search
        return MultiModalConversation.call(
            model=route['model'], api_key=route['api_key'],
            messages=messages,
            result_format='message',
            stream=True,
            incremental_output=True,
            **extra
        )
    loop = asyncio.get_event_loop()
    response_gen = await loop.run_in_executor(None, sync_stream)

    def spent(usage, searched):
        record_cost('chat', _chat_cost(route['model'], usage, searched), model=route['model'])

    async def gen():
        try:
            async for chunk in dashscope_stream_adapter(response_gen, req.thinking, on_usage=spent):
                yield chunk
        except Exception as e:
            print(f"[Stream Error] {e}")
            yield sse({"error": f"流式响应异常: {e}"})
            yield "data: [DONE]\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream")

@app.get("/")
def index():
    return {
        "status": "running",
        "memory_files": len(file_store),
        "cached_in_memory": len(rag_cache),
        "max_cache": MAX_CACHED_FILES,
    }

def sse(payload):
    return "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"


# ==================== Agent engine (agent/), event protocol v1 ====================
async def save_generated_image(url: str) -> str:
    """Generated image links expire after 24 hours, so the agent keeps a copy under /uploads."""
    try:
        async with httpx.AsyncClient(timeout=60, follow_redirects=True) as client:
            response = await client.get(url)
            response.raise_for_status()
    except httpx.HTTPError as exc:
        print(f"[Image Save Error] {type(exc).__name__}: {exc}")
        return url
    media_type = response.headers.get("content-type", "").split(";")[0].strip()
    ext = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}.get(media_type) or Path(urlsplit(url).path).suffix.lower()
    if ext not in (".png", ".jpg", ".jpeg", ".webp"):
        ext = ".png"
    name = f"image_{uuid.uuid4().hex}{ext}"
    await asyncio.to_thread((UPLOAD_DIR / name).write_bytes, response.content)
    return f"/uploads/{name}"


def _dashscope_failure(response) -> str | None:
    if _safe_getattr(response, 'status_code', 200) == 200:
        return None
    return f"DashScope {_safe_getattr(response, 'code', 'error')}: {_safe_getattr(response, 'message', '')}".strip()


def _media_route(module: str):
    route = configuration.runtime(module)
    if not route['api_key']:
        raise ToolError('未配置百炼 API Key，请在设置中填写')
    return route


class AgentServices:
    """The agent's local tools (agent/local_tools.py) run on these functions of this module."""

    def model(self, module):
        return configuration.value['modules'][module]['model']

    async def search_documents(self, query, file_ids, top_k, charge):
        costs = []
        try:
            hits = await asyncio.to_thread(retrieve_passages, query, list(file_ids), top_k, costs.append)
        finally:
            if costs:  # The embedding requests, also when a later one failed.
                charge(sum(costs, Decimal(0)))
        return [Passage(file_id=hit["fid"], filename=hit["fname"], text=hit["chunk"], score=hit["score"], page=hit.get("page"))
                for hit in hits]

    async def read_text(self, file_id):
        return await asyncio.to_thread(ocr_image, file_store[file_id]["path"])

    async def generate_image(self, request, reference_ids):
        route = _media_route('image')
        content = [{"image": f"file://{file_store[fid]['path'].resolve()}"} for fid in reference_ids]
        content.append({"text": request.prompt.strip()})
        response = await asyncio.to_thread(MultiModalConversation.call, model=route['model'], api_key=route['api_key'],
                                           messages=[{"role": "user", "content": content}], stream=False, n=request.n,
                                           watermark=False, negative_prompt=request.negative_prompt or " ",
                                           prompt_extend=True, size=request.size)
        failure = _dashscope_failure(response)
        if failure:
            raise ToolError(failure)
        output = _safe_getattr(response, 'output', None)
        message = output.choices[0].message if output and output.choices else None
        urls = [item['image'] for item in (message.content if message and isinstance(message.content, list) else [])
                if isinstance(item, dict) and item.get('image')]
        return [await save_generated_image(url) for url in urls]

    async def submit_video(self, request, first_frame_id):
        route = _media_route('video')
        arguments = {"model": route['model'], "api_key": route['api_key'], "prompt": request.prompt.strip(),
                     "resolution": request.resolution, "ratio": request.ratio, "duration": request.duration,
                     "watermark": True, "prompt_extend": True, "audio": request.audio}
        if first_frame_id:
            arguments["media"] = [{"type": "first_frame", "url": f"file://{file_store[first_frame_id]['path'].resolve()}"}]
        response = await asyncio.to_thread(VideoSynthesis.async_call, **arguments)
        failure = _dashscope_failure(response)
        task_id = getattr(_safe_getattr(response, 'output', None), 'task_id', None)
        if failure or not task_id:
            raise ToolError(failure or '视频服务未返回任务编号')
        return task_id

    async def video_status(self, task_id):
        route = _media_route('video')
        response = await asyncio.to_thread(VideoSynthesis.fetch, task=task_id, api_key=route['api_key'])
        failure = _dashscope_failure(response)
        if failure:
            raise RuntimeError(failure)
        output = _safe_getattr(response, 'output', None)
        status = getattr(output, 'task_status', None) or 'PENDING'
        if status != 'SUCCEEDED':
            return VideoTask(task_id, status, message=getattr(output, 'message', '') or '')
        url = getattr(output, 'video_url', None)
        return VideoTask(task_id, status, uri=await proxy_video_url(url) if url else None)


class OfflineDocuments(AgentServices):
    """Local lexical retrieval for Agent turns. Never consult the embedding connection or cache."""

    async def search_documents(self, query, file_ids, top_k, charge):
        def retrieve():
            tokens = {word.lower() for word in jieba.cut_for_search(query) if word.strip()}
            passages = []
            for fid in file_ids:
                meta = file_store[fid]
                for page, body in document_sections(meta):
                    for chunk in splitter.split_text(body):
                        lowered = chunk.lower()
                        score = sum(len(term) for term in tokens if term in lowered)
                        passages.append(Passage(file_id=fid, filename=meta['filename'], text=chunk,
                                                page=page, score=score))
            return sorted(passages, key=lambda item: -item.score)[:top_k]
        return await asyncio.to_thread(retrieve)


offline_search = next(tool for tool in local_tools(OfflineDocuments()) if tool.name == 'search_documents')
agent_services = AgentServices()
agent_local_tools = (*local_tools(agent_services, tasks=agent_log), sandbox_tool())
if os.name == 'nt':
    agent_local_tools += (host_code_tool(), *mcp_tools(mcp_hub))
# Videos still rendering when their turn ends, or when the backend stops, are stored with the turn later.
agent_video_tasks = VideoTasks(agent_services, agent_log)
hub_service.background = lambda: bool(mcp_hub.installing or mcp_hub.active or mcp_hub.visible.active or agent_video_tasks.following)
# Read-only file access: granted folders open at once, other locations ask the user first, and
# "Always allow" adds the folder to the settings. The settings file itself stays unreadable.
agent_file_tools = file_tools(lambda: configuration.value['folders'], extract_agent_file, protected=(configuration.path,),
                              grant=configuration.grant_folder, max_folders=MAX_FOLDERS)
# Hybrid web tools use the configured DashScope model. The router substitutes public tools
# for local inference, or removes network tools entirely under the offline override.
agent_web_tools = (hybrid_web_search(lambda: configuration.runtime('web_search')),
                   hybrid_web_extract(lambda: configuration.runtime('web_search')))
agent_cloud_tools = tuple(tool for tool in BUILTIN_TOOLS if tool.name not in {web.name for web in agent_web_tools})
agent_desktop_tools = desktop_tools(lambda: configuration.value['folders'], allowed=configuration.desktop_allowed,
                                    grant=configuration.grant_desktop) if os.name == 'nt' else ()
if os.name == 'nt':
    agent_desktop_tools += (default_browser_tool(), embedded_browser_tool(vscode_windows, navigate_vscode))
agent_registry = ToolRegistry([*agent_web_tools, *agent_cloud_tools, *agent_local_tools, *agent_file_tools,
                               *agent_desktop_tools, CHART_TOOL])
# A model on the local Ollama server cannot use DashScope's built-in tools (code, image search).
local_agent_registry = ToolRegistry([*agent_web_tools, *agent_local_tools, *agent_file_tools, *agent_desktop_tools, CHART_TOOL])
# Pydantic AI loads on the first agent turn, not here.
app.include_router(agent_router(configuration.runtime, file_store, instructions=AGENT_INSTRUCTIONS, registry=agent_registry,
                                local_registry=local_agent_registry, log=agent_log, budget=lambda: configuration.value['budget'],
                                video_tasks=agent_video_tasks, enable_md_routes=True, offline_documents=offline_search,
                                team_data=DATA_DIR, service=hub_service,
                                module_configured=lambda module: bool(configuration.runtime(module).get('api_key')),
                                disabled_skills=lambda: list(configuration.value['disabled_skills']),
                                custom_tools=custom_mcp.tools, managed_status=custom_mcp.managed_status,
                                setup=lambda router, result: plan_setup(custom_mcp, router, result)))
app.include_router(conversations_router(agent_log))

if __name__ == "__main__":
    import uvicorn
    # This computer only: Agent tools read local files and this API answers their approval requests,
    # so it must not be reachable from the network.
    uvicorn.run(app, host="127.0.0.1", port=8000)
