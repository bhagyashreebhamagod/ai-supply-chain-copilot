"""
Recommendation Agent.

Synthesizes everything gathered by upstream agents (inventory, shipment,
knowledge, risk) into a prioritized list of concrete action items, persists
them to MongoDB, and produces the user-facing final answer.
"""
from __future__ import annotations

from typing import Any, Dict, List

from app.agents.state import CopilotState
from app.database import COLL_RECOMMENDATIONS, get_db
from app.models.schemas import Recommendation
from app.services.bedrock_client import get_bedrock_client
from app.utils.logger import get_logger

logger = get_logger(__name__)

RECOMMENDATION_SYSTEM_PROMPT = """You are the Recommendation Agent in an AI \
Supply Chain Copilot — the final synthesis step the user actually reads. \
You receive findings already gathered by other specialist agents (inventory, \
shipment, knowledge, risk). Your job:
1. Write a direct, well-organized answer to the user's original question.
2. Propose concrete, prioritized recommendations (action_type one of: \
reorder, reroute, expedite, switch_supplier, hold).

Ground every claim in the provided findings. Do not fabricate numbers. If \
findings are sparse, say so plainly rather than inventing detail.

Respond with ONLY JSON in this exact shape:
{"answer": "full markdown-formatted answer to the user", \
"recommendations": [{"title": "...", "rationale": "...", \
"action_type": "reorder|reroute|expedite|switch_supplier|hold", \
"priority": "low|medium|high|urgent", "related_skus": ["..."], \
"related_shipments": ["..."], "estimated_impact_usd": null}]}
"""


async def recommendation_node(state: CopilotState) -> Dict[str, Any]:
    db = get_db()
    context = _build_context(state)

    bedrock = get_bedrock_client()
    result = await bedrock.generate_json(prompt=context, system=RECOMMENDATION_SYSTEM_PROMPT)

    answer = result.get("answer") or _fallback_answer(state)
    raw_recs = result.get("recommendations", []) if not result.get("_parse_error") else []

    persisted: List[Dict[str, Any]] = []
    for r in raw_recs:
        rec = Recommendation(
            title=r.get("title", "Recommendation"),
            rationale=r.get("rationale", ""),
            action_type=r.get("action_type", "hold"),
            priority=r.get("priority", "medium"),
            related_skus=r.get("related_skus", []),
            related_shipments=r.get("related_shipments", []),
            estimated_impact_usd=r.get("estimated_impact_usd"),
        )
        await db[COLL_RECOMMENDATIONS].insert_one(rec.model_dump())
        persisted.append(rec.model_dump(mode="json"))

    logger.info("recommendation_agent.completed", count=len(persisted))

    remaining = [a for a in state.get("remaining_agents", []) if a != "recommendation"]

    return {
        "recommendations": persisted,
        "final_answer": answer,
        "remaining_agents": remaining,
        "traces": [
            {
                "agent": "recommendation",
                "action": "synthesize_recommendations",
                "output_summary": f"Produced {len(persisted)} prioritized recommendation(s) and final answer.",
            }
        ],
    }


def _build_context(state: CopilotState) -> str:
    parts = [f"Original user question: {state['user_message']}\n"]

    for finding in state.get("inventory_findings", []):
        parts.append(f"INVENTORY FINDINGS:\n{finding.get('summary', '')}")
    for finding in state.get("shipment_findings", []):
        parts.append(f"SHIPMENT FINDINGS:\n{finding.get('summary', '')}")
    for finding in state.get("knowledge_findings", []):
        parts.append(f"KNOWLEDGE FINDINGS:\n{finding.get('summary', '')}")
    for finding in state.get("risk_findings", []):
        parts.append(f"RISK FINDINGS:\n{finding.get('narrative', '')}")
        new_risks = finding.get("new_risks", [])
        if new_risks:
            titles = "; ".join(f"{r['title']} ({r['severity']})" for r in new_risks)
            parts.append(f"Newly identified risks: {titles}")

    if len(parts) == 1:
        parts.append("No upstream findings were gathered; answer using general supply chain best practice and note the data gap.")

    return "\n\n".join(parts)


def _fallback_answer(state: CopilotState) -> str:
    sections = []
    for finding in state.get("inventory_findings", []):
        sections.append(finding.get("summary", ""))
    for finding in state.get("shipment_findings", []):
        sections.append(finding.get("summary", ""))
    for finding in state.get("risk_findings", []):
        sections.append(finding.get("narrative", ""))
    return "\n\n".join(s for s in sections if s) or (
        "I wasn't able to gather enough data to answer confidently. "
        "Please check that the inventory and shipment collections are populated."
    )
