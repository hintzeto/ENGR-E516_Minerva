import os 

# Agents run as Langflow flows: POST {LANGFLOW_URL}/api/v1/run/{flow}
LANGFLOW_URL = (os.getenv("LANGFLOW_URL") or "http://localhost:7860").rstrip("/")
LANGFLOW_API_KEY = os.getenv("LANGFLOW_API_KEY", "")
TUTOR_FLOW = os.getenv("LANGFLOW_TUTOR_FLOW", "tutor")
PLANNER_FLOW = os.getenv("LANGFLOW_PLANNER_FLOW", "planner")
FEEDBACK_FLOW = os.getenv("LANGFLOW_FEEDBACK_FLOW", "feedback")

# Timeout for model - 300 seconds to account for CPU model inference  
REQUEST_TIMOUT_SECONDS = float(os.getenv("REQUEST_TIMEOUT_SECONDS", "300"))

MAX_CHARS_PER_FILE = 20_000
MAX_UPLOAD_MB = 50 

# Database: course materials with pgvector
# Databse VM's private IP. Same databse as the UI's user table
DATABASE_URI = os.getenv("DATABASE_URI", "")
EMBED_MODEL = "BAAI/bge-small-en-v1.5"  # 384-number vectors(CPU)
CHUNK_CHARS = 800                       # Chars per stored chunk 
TOP_K = int(os.getenv("TOP_K", "4"))    # chunks sent to model per question