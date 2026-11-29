import io 
import json 
import re
import uuid
from datetime import datetime
from functools import lru_cache

from pgvector.sqlalchemy import Vector
from sqlalchemy import Float, Integer, String, Text, create_engine, delete, select
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

from . import config 

if not config.DATABASE_URI:
    raise RuntimeError("DATABASE_URI is not set. Add it to api/.env (see api/.env.example).")

engine = create_engine(config.DATABASE_URI, pool_pre_ping=True)
Session = sessionmaker(engine)

class UnreadableFile(Exception): 
    """The uploaded file's contents cannot be extracted"""

def extract_text(filename: str, data: bytes, max_chars: int | None = config.MAX_CHARS_PER_FILE) -> str: 
    name = filename.lower()
    try: 
        if name.endswith(".pdf"): 
            from pypdf import PdfReader
            reader = PdfReader(io.BytesIO(data))
            text = "\n".join(f"[page {i}]\n{p.extract_text() or ''}" for i, p in enumerate(reader.pages, start=1))
        elif name.endswith(".docx"): 
            from docx import Document
            text = "\n".join(p.text for p in Document(io.BytesIO(data)).paragraphs)
        elif name.endswith(".pptx"):
            from pptx import Presentation
            slides = []
            for i, slide in enumerate(Presentation(io.BytesIO(data)).slides, start=1):
                parts = [s.text_frame.text for s in slide.shapes if s.has_text_frame]
                slides.append(f"[slide {i}]\n" + "\n".join(parts))
            text = "\n".join(slides)
        elif name.endswith(".ipynb"):
            cells = json.loads(data).get("cells", [])
            text = "\n\n".join("".join(c.get("source", [])) for c in cells)
        else:
            text = data.decode("utf-8", errors="replace")
    except Exception as err:
        raise UnreadableFile(f"Couldn't read the text in {filename}. Is the file valid?") from err
    return text.strip()[:max_chars]

class Base(DeclarativeBase): 
    pass

class Chunk(Base): 
    """One piece of an uploaded file, with its embedding for searches"""
    __tablename__ = "material_chunks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    material_id: Mapped[str] = mapped_column(String(16), index=True)
    user_id: Mapped[str] = mapped_column(String(100), index=True)
    course: Mapped[str] = mapped_column(String(200), index=True)
    filename: Mapped[str] = mapped_column(String(255))
    size_kb: Mapped[float] = mapped_column(Float)
    uploaded: Mapped[str] = mapped_column(String(20))
    page: Mapped[int] = mapped_column(Integer)
    text: Mapped[str] = mapped_column(Text)
    embedding = mapped_column(Vector(384))

def init_db() -> None: 
    """Create table if it doesn't exit(pgvector is enabled in db/init.sql)"""
    Base.metadata.create_all(engine)

@lru_cache
def _embedder(): 
    """Load the embedding model once(Downloads ~70mb on first use)"""
    from fastembed import TextEmbedding
    return TextEmbedding(config.EMBED_MODEL)

def _embed(texts: list[str]) -> list[list[float]]: 
    return [vector.tolist() for vector in _embedder().embed(texts)]

def _chunks(text: str) -> list[tuple[int, str]]:
    """Split text into (page, chunk) pairs, using the [page N] / [slide N] markers."""
    pieces = re.split(r"\[(?:page|slide) (\d+)\]\n", text)
    pages = [(1, pieces[0])] + [(int(n), body) for n, body in zip(pieces[1::2], pieces[2::2])]
    result = []
    for page, body in pages:
        body = body.strip()
        for start in range(0, len(body), config.CHUNK_CHARS):
            result.append((page, body[start:start + config.CHUNK_CHARS]))
    return [(page, chunk) for page, chunk in result if chunk.strip()]

def add_material(user_id: str, filename: str, data: bytes, course: str | None) -> dict:
    """Extract, split, embed, and store an upload. Returns its record."""
    chunks = _chunks(extract_text(filename, data, max_chars=None))
    if not chunks:
        raise UnreadableFile(f"{filename} doesn't contain any readable text.")
    record = {
        "id": uuid.uuid4().hex[:8],
        "name": filename,
        "size_kb": round(len(data) / 1024, 1),
        "course": course or "Unassigned",
        "uploaded": datetime.now().strftime("%Y-%m-%d %H:%M"),
    }
    vectors = _embed([chunk for _, chunk in chunks])
    with Session() as session:
        session.add_all(
            Chunk(material_id=record["id"], user_id=user_id, course=record["course"],
                  filename=filename, size_kb=record["size_kb"], uploaded=record["uploaded"],
                  page=page, text=chunk, embedding=vector)
            for (page, chunk), vector in zip(chunks, vectors)
        )
        session.commit()
    return record


def list_materials(user_id: str) -> list[dict]:
    """One record per uploaded file (not per chunk)."""
    query = (select(Chunk.material_id, Chunk.filename, Chunk.size_kb, Chunk.course, Chunk.uploaded)
             .where(Chunk.user_id == user_id).distinct().order_by(Chunk.uploaded))
    with Session() as session:
        rows = session.execute(query).all()
    return [{"id": r.material_id, "name": r.filename, "size_kb": r.size_kb,
             "course": r.course, "uploaded": r.uploaded} for r in rows]


def delete_material(user_id: str, material_id: str) -> bool:
    """Delete all of a file's chunks. True if it existed."""
    with Session() as session:
        result = session.execute(delete(Chunk).where(Chunk.user_id == user_id,
                                                     Chunk.material_id == material_id))
        session.commit()
    return result.rowcount > 0

def material_context(user_id: str, course: str, question: str) -> tuple[str, list[dict]]:
    """The TOP_K chunks closest in meaning to the question, from this user's course files."""
    question_vector = _embed([question])[0]
    query = (select(Chunk)
             .where(Chunk.user_id == user_id, Chunk.course.in_([course, "Unassigned"]))
             .order_by(Chunk.embedding.cosine_distance(question_vector))
             .limit(config.TOP_K))
    with Session() as session:
        rows = session.scalars(query).all()
    context = "\n\n".join(f"### {r.filename} (page {r.page})\n{r.text}" for r in rows)
    sources = [{"file": r.filename, "page": r.page, "snippet": r.text[:200]} for r in rows]
    return context, sources