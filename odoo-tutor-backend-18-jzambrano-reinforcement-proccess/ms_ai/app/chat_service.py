import json
import logging
import re
from typing import Optional, TypedDict

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI
from langgraph.graph import END, StateGraph
from sentence_transformers import SentenceTransformer

from .models import ChatResponse
from .redis_manager import redis_manager
from .vectordb import get_chroma_collection

logger = logging.getLogger(__name__)

# =========================
# LLM
# =========================

llm = ChatOpenAI(
    model="gpt-4o-2024-11-20",
    temperature=0.2,
)

# =========================
# STATE
# =========================


class TutorState(TypedDict):
    last_known_module: str | None
    paused: bool

    session_id: str
    message: str
    context_model: str

    lang: str

    mode: str
    exercise_id: str | None
    required_module: str | None
    current_step: int | None
    response: str | None
    detour_question: str | None

    exercise_document: str | None


# =========================
# ENTRYPOINT
# =========================


async def process_chat(
    *,
    session_id: str,
    message: str,
    context_model: str,
) -> ChatResponse:
    logger.info(
        f"[PROCESS_CHAT] session={session_id} "
        f"message='{message}' context_model={context_model}"
    )

    result = await tutor_graph.ainvoke(
        {
            "session_id": session_id,
            "message": message,
            "context_model": context_model,
            "lang": detect_language(message),
        }
    )

    # Persist state
    await redis_manager.update_session(
        session_id,
        {
            k: result[k]
            for k in (
                "mode",
                "exercise_id",
                "required_module",
                "current_step",
                "paused",
                "last_known_module",
                "lang",
                "exercise_document",
            )
            if k in result
        },
    )

    response_text = result.get("response")

    # Fallback to general tutor ONLY if no node answered
    if response_text is None:
        response_text = await general_tutor_response(
            message=message,
            context_model=context_model,
        )

    return ChatResponse(
        response=response_text,
        exercise_id=result.get("exercise_id"),
        fallback=False,
    )


MODULE_LABELS = {
    "sale": "Sales",
    "sale.order": "Sales",
    "stock": "Inventory",
    "stock.move": "Inventory",
    "purchase": "Purchase",
    "account": "Accounting",
    "mrp": "Manufacturing",
}

MESSAGES = {
    "clarify_request": {
        "en": "Please clarify your request.",
        "es": "¿Puedes aclarar tu solicitud?",
    },
    "exercise_cancelled": {
        "en": "Okay, exercise cancelled.",
        "es": "Listo, ejercicio cancelado.",
    },
    "exercise_completed": {
        "en": "Exercise completed.",
        "es": "Ejercicio completado.",
    },
    "say_next": {
        "en": "Say 'next' when you’re ready for the next step.",
        "es": "Di 'next' cuando estés listo para el siguiente paso.",
    },
    "continue_exercise_question": {
        "en": "You left the {app} app. Do you want to continue the exercise?",
        "es": "Saliste de la app {app}. ¿Quieres continuar el ejercicio?",
    },
    "please_open_app": {
        "en": "Please open the {app} app.",
        "es": "Por favor abre la app {app}.",
    },
    "please_return_app": {
        "en": "Please return to the {app} app.",
        "es": "Por favor vuelve a la app {app}.",
    },
    "step_prefix": {
        "en": "Step {n}: {text}",
        "es": "Paso {n}: {text}",
    },
    "confirm_step_by_step": {
        "en": "Do you want step-by-step instructions for {goal}?",
        "es": "¿Quieres instrucciones paso a paso para {goal}?",
    },
    "cancelled": {
        "en": "Okay, exercise cancelled.",
        "es": "Listo, ejercicio cancelado.",
    },
}


def t(key: str, lang: str, **kwargs) -> str:
    lang = lang if lang in ("en", "es") else "en"
    template = MESSAGES.get(key, {}).get(lang) or MESSAGES.get(key, {}).get("en") or key
    return template.format(**kwargs)


# =========================
# HELPERS
# =========================

_embedding_model = None


def detect_language(text: str) -> str:
    t = (text or "").strip().lower()
    if not t:
        return "en"

    # Strong signals (characters)
    if "¿" in t or "¡" in t or "ñ" in t:
        return "es"

    # Token-based detection (handles start/end of string)
    tokens = set(re.findall(r"[a-záéíóúüñ]+", t))

    spanish_tokens = {
        "que",
        "como",
        "donde",
        "por",
        "qué",
        "porque",
        "para",
        "puedes",
        "ayuda",
        "ventas",
        "inventario",
        "factura",
        "presupuesto",
        "modulo",
        "módulo",
        "encuentro",
        "indicar",
        "crear",
        "regla",
    }

    if tokens & spanish_tokens:
        return "es"

    return "en"


async def awaiting_resume_confirmation_node(state: TutorState):
    msg = (state.get("message") or "").strip()
    lang = state["lang"]

    # 1) Explicit cancel → delete session (destructive)
    if is_cancel(msg):
        await redis_manager.delete_session(state["session_id"])
        return {
            "mode": "idle",
            "response": t("exercise_cancelled", lang),
        }

    # 2) Yes/continue → resume at the same step
    if is_yes(msg) or is_next(msg):
        step_index = state.get("current_step") or 0
        step = await get_step_from_vector_db(
            state,
            step_index,
            lang,
        )
        return {
            "mode": "exercise_active",
            "paused": False,
            "response": step,
        }

    # 3) No/later → pause (non-destructive, keep progress)
    if is_no_or_pause(msg):
        return {
            "mode": "paused_exercise",
            "paused": True,
            "response": (
                "Okay, I’ll pause the exercise. Say “continue” when you want to resume."
                if lang == "en"
                else "Perfecto, pauso el ejercicio. Di “continuar” cuando quieras retomarlo."
            ),
        }

    # 4) Unclear → re-prompt
    return {
        "mode": "awaiting_resume_confirmation",
        "response": (
            "Do you want to continue the exercise? (yes / later / cancel)"
            if lang == "en"
            else "¿Quieres continuar el ejercicio? (sí / más tarde / cancelar)"
        ),
    }


def human_module_name(module: str | None) -> str | None:
    if not module:
        return None

    module = module.lower().strip()
    base = module.split(".", 1)[0]

    return MODULE_LABELS.get(module) or MODULE_LABELS.get(base) or base.capitalize()


def get_embedding_model():
    global _embedding_model
    if _embedding_model is None:
        _embedding_model = SentenceTransformer("paraphrase-multilingual-MiniLM-L12-v2")
    return _embedding_model


def is_yes(message: str) -> bool:
    return message.strip().lower() in {
        "yes",
        "y",
        "yeah",
        "yep",
        "sí",
        "si",
        "s",
        "ok",
        "okay",
        "sure",
    }


def is_next(message: str) -> bool:
    msg = (message or "").strip().lower()
    return msg in {
        "next",
        "n",
        "continue",
        "go on",
        "done",
        "proceed",
        "siguiente",
        "sig",
        "continuar",
        "continua",
        "listo",
        "hecho",
        "dale",
    }


def is_cancel(message: str) -> bool:
    """User explicitly wants to end/reset the exercise."""
    msg = (message or "").strip().lower()
    if not msg:
        return False

    patterns = [
        # English
        r"\bcancel\b",
        r"\bquit\b",
        r"\bexit\b",
        r"\bend exercise\b",
        r"\bcancel exercise\b",
        r"\bstop exercise\b",
        # Spanish
        r"\bcancelar\b",
        r"\bsalir\b",
        r"\bterminar\b",
        r"\bcancelar ejercicio\b",
        r"\bsalir del ejercicio\b",
        r"\bterminar ejercicio\b",
    ]
    return any(re.search(p, msg) for p in patterns)


def is_no_or_pause(message: str) -> bool:
    """User wants to stop for now but keep progress."""
    msg = (message or "").strip().lower()
    if not msg:
        return False

    patterns = [
        # English
        r"\bnot now\b",
        r"\blater\b",
        r"\bstop for now\b",
        r"\bpause\b",
        # Spanish
        r"\bahora no\b",
        r"\bmás tarde\b",
        r"\bmas tarde\b",
        r"\bluego\b",
        r"\bdespués\b",
        r"\bdespues\b",
        r"\bpausa\b",
    ]
    return any(re.search(p, msg) for p in patterns)


def is_unclear(message: str) -> bool:
    msg = (message or "").strip().lower()
    # Empty or something like "?" or unrelated short stuff
    return not msg or msg in {"?", "¿?", "idk", "no sé", "nose"}


def get_module_from_model(model: str | None) -> str | None:
    if not model:
        return None
    model = model.strip().lower()
    return model.split(".", 1)[0] if "." in model else model


async def get_step_from_vector_db(
    state: TutorState,
    step_index: int,
    lang: str,
) -> Optional[str]:
    raw_doc = state.get("exercise_document")

    if not raw_doc:
        return None

    document = json.loads(raw_doc)
    steps = document.get("steps", [])

    if step_index < 0 or step_index >= len(steps):
        return None

    step_text = steps[step_index].get("instruction")

    return t(
        "step_prefix",
        lang,
        n=step_index + 1,
        text=step_text,
    )


async def general_tutor_response(
    *,
    message: str,
    context_model: str | None,
) -> str:
    lang = detect_language(message)

    system_prompt = (
        "You are an expert Odoo tutor for Odoo version 18.\n"
        "Answer clearly and practically.\n"
        "If the user asks HOW to do something, explain it.\n"
        "If they ask WHAT something is, explain its purpose.\n"
        "Keep answers concise but helpful.\n"
    )

    if lang == "es":
        system_prompt += (
            "\nIMPORTANT: The user is speaking Spanish.\n"
            "Answer ONLY in clear, neutral Spanish.\n"
            "Do NOT mix languages.\n"
            "Do NOT use English technical jargon unless unavoidable.\n"
        )
    else:
        system_prompt += "\nIMPORTANT: Answer ONLY in English.\n"

    if context_model:
        system_prompt += (
            f"\nCurrent Odoo model context: {context_model}\n"
            "Use this context if relevant."
        )

    messages = [
        SystemMessage(content=system_prompt),
        HumanMessage(content=message),
    ]

    response = await llm.ainvoke(messages)
    return response.content.strip()


# =========================
# NODES
# =========================


async def load_session(state: TutorState):
    session = await redis_manager.get_session(state["session_id"]) or {}

    # Sticky context
    if "context" in session and not state.get("context_model"):
        ctx = session.get("context")
        if isinstance(ctx, dict):
            state["context_model"] = ctx.get("model")

    # Sticky language
    if session.get("lang") and not state.get("lang"):
        state["lang"] = session["lang"]
    elif not state.get("lang"):
        state["lang"] = detect_language(state.get("message", ""))

    return {**session, **state}


async def idle_node(state: TutorState):
    user_msg = state["message"].strip()
    lang = state["lang"]

    if not user_msg:
        return {
            "mode": "idle",
            "response": t("clarify_request", lang),
        }

    # 1️ Get structured collection
    collection = get_chroma_collection("exercises_structured")

    # 2️ Generate user embedding
    model = get_embedding_model()
    user_embedding = model.encode(user_msg).tolist()

    # 3️ Query ANN (retrieve top candidates)
    results = collection.query(
        query_embeddings=[user_embedding],
        n_results=3,
        include=["metadatas", "documents", "distances"],
    )

    ids = results.get("ids", [[]])[0]
    metadatas = results.get("metadatas", [[]])[0]
    distances = results.get("distances", [[]])[0]

    if not ids or not distances:
        return {"mode": "idle", "response": None}

    # 4️ Select best candidate (lowest distance)
    best_index = 0
    best_dist = distances[0]

    # If Chroma does not guarantee sorting, enforce it:
    for i, dist in enumerate(distances):
        if dist < best_dist:
            best_dist = dist
            best_index = i

    MAX_DISTANCE = 0.80

    # 5️ Reject if best match is too far
    if best_dist > MAX_DISTANCE:
        logger.info(f"[NO MATCH] best_distance={best_dist}")
        return {"mode": "idle", "response": None}

    # 6️ Extract best candidate data
    best_id = ids[best_index]
    best_meta = metadatas[best_index]

    logger.info(f"[MATCH] id={best_id} distance={best_dist}")

    # 7️ Safely parse doc_json
    best_doc_json = None
    doc_json_raw = best_meta.get("doc_json")

    if doc_json_raw:
        try:
            best_doc_json = json.loads(doc_json_raw)
        except Exception as e:
            logger.warning(f"[DOC_JSON_PARSE_ERROR] {e}")

    # 8️ Extract goal
    raw_goal = best_meta.get("goal")

    if isinstance(raw_goal, dict):
        goal = raw_goal.get(lang) or raw_goal.get("en")
    elif isinstance(raw_goal, str):
        goal = raw_goal
    else:
        goal = "this exercise"

    # 9️⃣ Extract required module
    required_module = (
        best_meta.get("required_module")
        or (best_meta.get("required_modules") or [None])[0]
    )

    return {
        "mode": "awaiting_confirmation",
        "exercise_id": best_id,
        "required_module": required_module,
        "exercise_document": json.dumps(best_doc_json) if best_doc_json else None,
        "response": t(
            "confirm_step_by_step",
            lang,
            goal=goal,
        ),
    }


async def awaiting_confirmation_node(state: TutorState):
    if not is_yes(state["message"]):
        await redis_manager.delete_session(state["session_id"])

        lang = state["lang"]

        return {
            "mode": "idle",
            "response": t("exercise_cancelled", lang),
        }

    return {"mode": "check_module"}


async def check_module_node(state: TutorState):
    # Prevent re-trigger on reload
    if state.get("mode") == "exercise_active":
        return {"mode": "exercise_active"}

    required = state.get("required_module")
    required_human = human_module_name(required)
    current = get_module_from_model(state.get("context_model"))

    logger.info(
        f"[CHECK_MODULE] required={required} current={current} "
        f"context_model={state.get('context_model')}"
    )

    if required and current != required:
        lang = state["lang"]
        required_human = human_module_name(required)

        return {
            "mode": "awaiting_module",
            "required_module": required,
            "response": t(
                "please_open_app",
                lang,
                app=required_human,
            ),
        }

    step = await get_step_from_vector_db(
        state,
        0,
        state["lang"],
    )

    return {
        "mode": "exercise_active",
        "required_module": required,
        "current_step": 0,
        "response": step,
    }


async def awaiting_module_node(state: TutorState):
    required = state.get("required_module")
    required_human = human_module_name(required)
    current = get_module_from_model(state.get("context_model"))

    if current == required:
        step = await get_step_from_vector_db(
            state,
            state.get("current_step", 0),
            state["lang"],
        )
        return {
            "mode": "exercise_active",
            "response": step,
        }

    lang = state["lang"]
    required_human = human_module_name(required)

    return {
        "mode": "awaiting_module",
        "response": t(
            "please_open_app",
            lang,
            app=required_human,
        ),
    }


async def exercise_active_node(state: TutorState):
    current = get_module_from_model(state.get("context_model"))
    required = state.get("required_module")

    # Track last module we saw
    state["last_known_module"] = current

    # If user left the required module -> pause
    if required and current != required:
        lang = state["lang"]
        required_human = human_module_name(required)

        return {
            "mode": "paused_exercise",
            "paused": True,
            "response": t(
                "continue_exercise_question",
                lang,
                app=required_human,
            ),
        }

    # Auto-send step ONLY on context-only events (no user message)
    if not state["message"].strip():
        step = await get_step_from_vector_db(
            state,
            state.get("current_step", 0),
            state["lang"],
        )
        return {"mode": "exercise_active", "response": step}

    # Normal "next"
    msg = (state.get("message") or "").strip()

    # 1️ Exit always has highest priority
    if is_cancel(msg):
        await redis_manager.delete_session(state["session_id"])
        return {"mode": "idle", "response": t("exercise_cancelled", state["lang"])}

    # 2️ If user typed "next" or yes
    if is_next(msg) or is_yes(msg):
        next_step = state.get("current_step", 0) + 1

        step = await get_step_from_vector_db(
            state,
            next_step,
            state["lang"],
        )

        if not step:
            await redis_manager.delete_session(state["session_id"])
            return {
                "mode": "idle",
                "response": t("exercise_completed", state["lang"]),
            }

        return {
            "mode": "exercise_active",
            "current_step": next_step,
            "response": step,
        }

    # 3️ Otherwise → DETOUR
    return {
        "mode": "exercise_detour",
        "detour_question": msg,
    }


async def paused_exercise_node(state: TutorState):
    msg = (state.get("message") or "").strip()
    lang = state["lang"]

    if is_cancel(msg):
        await redis_manager.delete_session(state["session_id"])
        return {"mode": "idle", "response": t("exercise_cancelled", lang)}

    if is_yes(msg) or is_next(msg):  # allow "continue"/"next" to resume
        current = get_module_from_model(state.get("context_model"))
        required = state.get("required_module")

        if required and current != required:
            return {
                "mode": "awaiting_module",
                "paused": True,
                "response": t(
                    "please_return_app", lang, app=human_module_name(required)
                ),
            }

        step_index = state.get("current_step") or 0
        step = await get_step_from_vector_db(state, step_index, lang)
        return {"mode": "exercise_active", "paused": False, "response": step}

    return {
        "mode": "paused_exercise",
        "paused": True,
        "response": (
            "Exercise is paused. Say “continue” to resume or “cancel” to end it."
            if lang == "en"
            else "El ejercicio está en pausa. Di “continuar” para retomarlo o “cancelar” para terminarlo."
        ),
    }


async def exercise_detour_node(state: TutorState):
    question = state.get("detour_question") or ""
    current_step = state.get("current_step") or 0
    lang = state.get("lang") or "en"

    raw_doc = state.get("exercise_document")

    goal = ""
    step_text = ""

    if raw_doc:
        try:
            parsed = json.loads(raw_doc)

            document = parsed

            # Extract goal
            raw_goal = document.get("goal")
            if isinstance(raw_goal, dict):
                goal = raw_goal.get(lang) or raw_goal.get("en") or ""
            elif isinstance(raw_goal, str):
                goal = raw_goal

            # Extract current step
            steps = document.get("steps", [])
            if 0 <= current_step < len(steps):
                step_text = steps[current_step].get("instruction", "")

        except Exception as e:
            logger.error(f"[DETOUR_PARSE_ERROR] {e}")

    system_prompt = f"""
You are helping the user during an Odoo exercise.

Exercise goal:
{goal}

Current module:
{state.get("required_module")}

Current step:
{step_text}

The user asked:
"{question}"

If the question is related to this exercise or step, answer in that specific context.
Do NOT give generic Odoo explanations if the question clearly refers to this step.
Keep it concise and practical.

Answer the question clearly. Do NOT ask any follow-up questions.
"""

    messages = [
        SystemMessage(content=system_prompt.strip()),
        HumanMessage(content=question),
    ]

    response = await llm.ainvoke(messages)
    answer = response.content.strip()

    continue_prompt = (
        "Do you want to continue the exercise?"
        if lang == "en"
        else "¿Quieres continuar el ejercicio?"
    )

    return {
        "mode": "awaiting_resume_confirmation",
        "response": f"{answer}\n\n{continue_prompt}",
    }


# =========================
# GRAPH
# =========================

graph = StateGraph(TutorState)

# =========================
# NODES
# =========================

graph.add_node("load_session", load_session)
graph.add_node("idle", idle_node)
graph.add_node("awaiting_confirmation", awaiting_confirmation_node)
graph.add_node("check_module", check_module_node)
graph.add_node("awaiting_module", awaiting_module_node)
graph.add_node("exercise_active", exercise_active_node)
graph.add_node("paused_exercise", paused_exercise_node)
graph.add_node("exercise_detour", exercise_detour_node)
graph.add_node("awaiting_resume_confirmation", awaiting_resume_confirmation_node)

# =========================
# ENTRY POINT
# =========================

graph.set_entry_point("load_session")

# =========================
# ROUTING FROM load_session
# =========================

graph.add_conditional_edges(
    "load_session",
    lambda s: s.get("mode", "idle"),
    {
        "idle": "idle",
        "awaiting_confirmation": "awaiting_confirmation",
        "awaiting_module": "awaiting_module",
        "exercise_active": "exercise_active",
        "paused_exercise": "paused_exercise",
        "exercise_detour": "exercise_detour",
        "awaiting_resume_confirmation": "awaiting_resume_confirmation",
    },
)

graph.add_edge("exercise_detour", END)

graph.add_conditional_edges(
    "awaiting_resume_confirmation",
    lambda s: s.get("mode"),
    {
        "exercise_active": "exercise_active",
        "paused_exercise": "paused_exercise",
        "awaiting_resume_confirmation": "awaiting_resume_confirmation",
    },
)


# =========================
# CONFIRMATION → CHECK MODULE
# =========================

graph.add_edge("awaiting_confirmation", "check_module")

# =========================
# CHECK MODULE ROUTING
# =========================

graph.add_edge("check_module", END)

# =========================
# PAUSED EXERCISE ROUTING
# =========================

graph.add_conditional_edges(
    "paused_exercise",
    lambda s: s.get("mode"),
    {
        "idle": "idle",
        "awaiting_module": "awaiting_module",
        "exercise_active": "exercise_active",
    },
)

# =========================
# TERMINALS
# =========================

graph.add_edge("idle", END)
graph.add_edge("awaiting_module", END)
graph.add_conditional_edges(
    "exercise_active",
    lambda s: s.get("mode"),
    {
        "exercise_active": END,
        "exercise_detour": "exercise_detour",
        "paused_exercise": END,
        "idle": END,
    },
)


# =========================
# COMPILE
# =========================

tutor_graph = graph.compile()
