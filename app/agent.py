"""
app/agent.py — Agent orchestration: LLM reasoning + tool execution.

Exposes ``triage_complaint(complaint_text)`` which:
1. Creates a complaint record in SQLite.
2. Sends the text to an LLM via OpenRouter/OpenAI-compatible API with tool definitions.
3. Executes any tool calls the model requests and feeds results back.
4. Loops until the model calls ``submit_final_triage``.
5. Returns a structured result with the full reasoning trail.

Environment variables
---------------------
OPENROUTER_API_KEY   — Required. Get one at https://openrouter.ai/keys
"""

from __future__ import annotations

import json
import os
import sys
import traceback
from typing import Any

from dotenv import load_dotenv
from openai import OpenAI

from app import tools as T
from app.storage import create_complaint

# ── Bootstrap ─────────────────────────────────────────────────────────────

load_dotenv()  # reads .env if present

_openai_client: OpenAI | None = None
# Model selection: defaults to gpt-4o-mini (requires OPENROUTER_API_KEY with credits)
# Free/cheap options depend on your OpenRouter account tier
# To check available models on your account, visit: https://openrouter.ai/models
_MODEL: str = os.environ.get("OPENROUTER_MODEL", "openai/gpt-4o-mini")


def _get_client() -> OpenAI:
    global _openai_client
    if _openai_client is None:
        api_key = os.environ.get("OPENROUTER_API_KEY")
        if not api_key:
            raise ValueError("OPENROUTER_API_KEY environment variable not set. Get one at https://openrouter.ai/keys")
        _openai_client = OpenAI(
            base_url="https://openrouter.ai/api/v1",
            api_key=api_key,
        )
    return _openai_client


# ── System prompt ─────────────────────────────────────────────────────────

SYSTEM_PROMPT = """\
You are an intelligent triage agent for CampusFix, a university facility-management system.

Your job is to analyse each complaint, reason about it step by step, and produce a final triage verdict.

## Categories
Classify the complaint into exactly one of these categories:
- **electrical** — Power outlets, wiring, lights, sparking, electrical hazards.
- **plumbing** — Leaks, overflowing toilets or sinks, clogged drains, water issues.
- **it_network** — Wi-Fi, internet, network connectivity, computer lab equipment.
- **structural** — Ceiling cracks, broken elevators, doors, windows, building integrity.
- **other** — Anything that doesn't fit above (mold, pests, vending machines, noise, etc.).

## Urgency levels
- **critical** — Immediate safety hazard (fire, electrical sparking, gas leak, structural collapse risk). Requires urgent human dispatch.
- **high** — Significant disruption that needs attention today (overflowing toilet, no internet with deadline, plaster falling).
- **medium** — Notable problem but not an emergency (mold, leaking sink, grinding elevator that's still operational).
- **low** — Minor inconvenience (vending machine, lukewarm water, squeaky door).

## Rules
- DO NOT use keyword matching or hardcoded rules. Reason about each complaint on its merits.
- You have four tools available to help you analyse the complaint. Use them when they would help your reasoning.
- If the complaint is too vague to confidently classify (e.g. "something's wrong in my room"), call **ask_clarification** with a specific question about what you need to know.
- If you have enough information to make a decision, call **submit_final_triage** with your verdict.
"""


# ── Tool schemas ─────────────────────────────────────────────────────────

def _build_tool_schemas() -> list[dict]:
    """Return the tool definitions in OpenAI/OpenRouter function calling format."""
    return [
        {
            "type": "function",
            "function": {
                "name": "lookup_knowledge_base",
                "description": "Search the campus knowledge base for FAQ-style answers about policies, procedures, or common fixes.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "A natural-language question or keywords to look up.",
                        }
                    },
                    "required": ["query"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "check_department_availability",
                "description": "Check whether a campus maintenance department is currently available to handle work.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "department": {
                            "type": "string",
                            "enum": ["electrical", "plumbing", "it_network", "structural", "other"],
                            "description": "Which department to check.",
                        }
                    },
                    "required": ["department"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "draft_routing_ticket",
                "description": "Assign the complaint to a department with an urgency level and a summary, and persist it to the database.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "complaint_id": {
                            "type": "string",
                            "description": "The complaint's unique ID (provided in the system context).",
                        },
                        "category": {
                            "type": "string",
                            "enum": ["electrical", "plumbing", "it_network", "structural", "other"],
                            "description": "The category you determined for this complaint.",
                        },
                        "urgency": {
                            "type": "string",
                            "enum": ["critical", "high", "medium", "low"],
                            "description": "The urgency level you determined.",
                        },
                        "summary": {
                            "type": "string",
                            "description": "A short human-readable summary of the issue for the department.",
                        },
                    },
                    "required": ["complaint_id", "category", "urgency", "summary"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "ask_clarification",
                "description": "Call this when the complaint is too vague to classify confidently. Ask a specific question about what information you need.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "complaint_id": {
                            "type": "string",
                            "description": "The complaint's unique ID (provided in the system context).",
                        },
                        "question": {
                            "type": "string",
                            "description": "The specific question you need answered to triage this complaint.",
                        },
                    },
                    "required": ["complaint_id", "question"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "submit_final_triage",
                "description": "Submit your final triage verdict. Call this only when you have completed your reasoning and are ready to finalise.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "category": {
                            "type": "string",
                            "enum": ["electrical", "plumbing", "it_network", "structural", "other"],
                            "description": "The category you determined.",
                        },
                        "urgency": {
                            "type": "string",
                            "enum": ["critical", "high", "medium", "low"],
                            "description": "The urgency level you determined.",
                        },
                        "action_taken": {
                            "type": "string",
                            "enum": ["auto_resolved", "routed", "escalated", "flagged_for_review"],
                            "description": "What action should be taken.",
                        },
                        "explanation": {
                            "type": "string",
                            "description": "Your full reasoning in your own words. Explain why you chose this category, urgency, and action.",
                        },
                    },
                    "required": ["category", "urgency", "action_taken", "explanation"],
                },
            },
        },
    ]


# ── Tool dispatcher ──────────────────────────────────────────────────────

def _execute_tool_call(tool_call: Any, complaint_id: str) -> dict:
    """
    Dispatch a single tool call from the model to the corresponding Python
    function in ``app.tools`` and return a result dict suitable for the
    OpenAI tool response format.
    """
    name = tool_call.function.name
    try:
        args = json.loads(tool_call.function.arguments)
    except json.JSONDecodeError:
        return {
            "role": "tool",
            "tool_call_id": tool_call.id,
            "content": json.dumps({"error": "Invalid JSON in tool arguments."}),
        }

    try:
        if name == "lookup_knowledge_base":
            result = T.lookup_knowledge_base(**args)
        elif name == "check_department_availability":
            result = T.check_department_availability(**args)
        elif name == "draft_routing_ticket":
            args.setdefault("complaint_id", complaint_id)
            result = T.draft_routing_ticket(**args)
        elif name == "submit_final_triage":
            result = {**args, "_final": True}
        elif name == "ask_clarification":
            args.setdefault("complaint_id", complaint_id)
            result = T.ask_clarification(**args)
        else:
            result = {"error": f"Unknown tool: {name}"}

        return {
            "role": "tool",
            "tool_call_id": tool_call.id,
            "content": json.dumps(result),
        }
    except Exception as exc:
        return {
            "role": "tool",
            "tool_call_id": tool_call.id,
            "content": json.dumps({
                "error": f"{type(exc).__name__}: {exc}",
                "traceback": traceback.format_exc(),
            }),
        }


# ── Main triage function ─────────────────────────────────────────────────


def triage_complaint(complaint_text: str, complaint_id: str | None = None) -> dict:
    """
    Analyse *complaint_text* using the LLM + tools and return a structured
    triage result.

    Parameters
    ----------
    complaint_text : str
        The raw text of the complaint to triage.
    complaint_id : str or None
        If provided, use this existing complaint ID (don't create a new record).
        If None, a new complaint record is created in the database.

    Returns
    -------
    dict with keys:
        complaint_id   — UUID of the complaint record
        category       — one of the five categories
        urgency        — critical / high / medium / low
        action_taken   — the action the agent decided on
        explanation    — the model's reasoning in its own words
        reasoning_log  — list of every step (model messages, tool calls, results)
    """
    if complaint_id is None:
        complaint = create_complaint(complaint_text)
        complaint_id = complaint.id

    messages: list[dict] = [
        {
            "role": "system",
            "content": (
                SYSTEM_PROMPT
                + f"\n\n## Current complaint ID\n{complaint_id}\n\n"
                "Use this ID when calling draft_routing_ticket."
            ),
        },
        {
            "role": "user",
            "content": f"Please triage this complaint:\n\n{complaint_text}",
        },
    ]

    tools = _build_tool_schemas()
    reasoning_log: list[dict] = []
    final_result: dict | None = None
    iteration = 0
    MAX_ITERATIONS = 12

    while final_result is None and iteration < MAX_ITERATIONS:
        iteration += 1
        print(f"  [agent] Iteration {iteration}/{MAX_ITERATIONS} — calling model...", file=sys.stderr)
        try:
            response = _get_client().chat.completions.create(
                model=_MODEL,
                messages=messages,
                tools=tools,
                tool_choice="auto",
                temperature=0.2,
                max_tokens=2048,
                timeout=30,
            )
        except Exception as exc:
            # Log the failure in the reasoning trail and return a safe error
            reasoning_log.append({
                "step": "error",
                "content": f"Model call failed: {type(exc).__name__}: {exc}",
            })
            return {
                "complaint_id": complaint_id,
                "category": None,
                "urgency": None,
                "action_taken": f"error: {type(exc).__name__}",
                "explanation": "Agent failed to call model. See reasoning_log for details.",
                "reasoning_log": reasoning_log,
            }

        choice = response.choices[0]
        msg = choice.message

        if msg.content:
            reasoning_log.append({
                "step": "model_response",
                "content": msg.content,
            })

        if not msg.tool_calls:
            messages.append({
                "role": "assistant",
                "content": msg.content or "",
            })
            messages.append({
                "role": "user",
                "content": (
                    "Please use the available tools to analyse this complaint "
                    "and call submit_final_triage when you have a verdict."
                ),
            })
            continue

        assistant_msg: dict = {
            "role": "assistant",
            "content": msg.content or "",
            "tool_calls": [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {
                        "name": tc.function.name,
                        "arguments": tc.function.arguments,
                    },
                }
                for tc in msg.tool_calls
            ],
        }
        messages.append(assistant_msg)

        for tc in msg.tool_calls:
            reasoning_log.append({
                "step": "tool_call",
                "name": tc.function.name,
                "arguments": json.loads(tc.function.arguments),
            })

            tool_result = _execute_tool_call(tc, complaint_id)
            result_data = json.loads(tool_result["content"])

            reasoning_log.append({
                "step": "tool_result",
                "name": tc.function.name,
                "result": result_data,
            })

            messages.append(tool_result)

            if tc.function.name == "submit_final_triage" and result_data.get("_final"):
                final_result = result_data
                break
            if tc.function.name == "ask_clarification":
                final_result = {
                    "_clarification": True,
                    "question": result_data.get("question", ""),
                }
                break

    if final_result is None:
        reasoning_log.append({
            "step": "error",
            "content": f"Agent did not produce a final verdict after {MAX_ITERATIONS} iterations.",
        })
        return {
            "complaint_id": complaint_id,
            "category": None,
            "urgency": None,
            "action_taken": None,
            "explanation": "Agent loop timed out without reaching a verdict.",
            "reasoning_log": reasoning_log,
        }

    if final_result.get("_clarification"):
        question = final_result.get("question", "")
        return {
            "complaint_id": complaint_id,
            "category": None,
            "urgency": None,
            "action_taken": f"needs_clarification: {question}",
            "clarification_question": question,
            "explanation": "Complaint was too vague to classify. Clarification requested from the submitter.",
            "reasoning_log": reasoning_log,
        }

    return {
        "complaint_id": complaint_id,
        "category": final_result.get("category"),
        "urgency": final_result.get("urgency"),
        "action_taken": final_result.get("action_taken"),
        "explanation": final_result.get("explanation", ""),
        "reasoning_log": reasoning_log,
    }
