"""
tutor.py - The Tutor agent, as a plain function.

Two steps: find the student's course materials, then ask the model with them.
(LangGraph was removed; Langflow will take over the agent logic later.)
"""
from .. import llm, store
import logging
from sqlalchemy.exc import SQLAlchemyError
from ... import config, llm, store
log = logging.getLogger("minerva.tutor")

def tutor_answer(user_id: str, course: str, messages: list[dict]):
    """Returns (sources, token_stream)."""
    question = messages[-1]["content"]
    try:
        context, sources = store.material_context(user_id, course, question)
    except SQLAlchemyError:
        # Database down: still answer, just without course materials.
        log.exception("Course materials unavailable")
        context, sources = "", []
    prompt = list(messages)
    if context:
        prompt.insert(0, {"role": "system",
                          "content": "Course materials uploaded by the student:\n" + context})
    return sources, llm.stream(config.TUTOR_FLOW, prompt, f"{user_id}:{course}")
