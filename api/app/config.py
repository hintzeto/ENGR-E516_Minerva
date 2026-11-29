import os 

# Agents reach model with HTTP requests to {OPENAI_BASE_URL}/chat/completions
OPENAI_BASE_URL = os.getenv("OPENAI_BASE_URL") or "https://api.openai.com/v1"
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
# Timeout for model - 300 seconds to account for CPU model inference  
REQUEST_TIMOUT_SECONDS = float(os.getenv("REQUEST_TIMEOUT_SECONDS", "300"))

MAX_CHARS_PER_FILE = 20_000
MAX_CONTEXT_CHARS = 40_000
MAX_UPLOAD_MB = 50 

# Database: course materials with pgvector
# Databse VM's private IP. Same databse as the UI's user table
DATABASE_URI = os.getenv("DATABASE_URI", "")
EMBED_MODEL = "BAAI/bge-small-en-v1.5"  # 384-number vectors(CPU)
CHUNK_CHARS = 800                       # Chars per stored chunk 
TOP_K = int(os.getenv("TOP_K", "4"))    # chunks sent to model per question