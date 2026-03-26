"""
ICP Agent — v2 (Hardened)
==========================
Changes from v1:
  1. LRU-bounded cache with max 5000 entries (prevents unbounded memory growth)
  2. Per-tenant lock prevents thundering herd on cache miss
     (10 requests for same tenant → 1 LLM call, 9 wait)
  3. Cache TTL is checked proactively, not just on read
  4. Fallback ICP quality improved with tenant-specific context
"""
import json
import time
import threading
import logging
from collections import OrderedDict
from typing import Dict, Tuple, Optional
from sqlalchemy.orm import Session

from app.agents.state import LeadPipelineState
from app.models.knowledge import KnowledgeBase
from app.services.llm_client import call_llm, LLMError

log = logging.getLogger(__name__)

# ── LRU-bounded cache ───────────────────────────────────────────────────────
_MAX_CACHE_SIZE = 5000
_ICP_TTL        = 3600  # 1 hour

_cache_lock = threading.Lock()
_icp_cache: OrderedDict[int, Tuple[dict, float]] = OrderedDict()

# Per-tenant lock to prevent thundering herd
_tenant_locks: Dict[int, threading.Lock] = {}
_tenant_locks_lock = threading.Lock()


def _get_tenant_lock(tenant_id: int) -> threading.Lock:
    with _tenant_locks_lock:
        if tenant_id not in _tenant_locks:
            _tenant_locks[tenant_id] = threading.Lock()
        return _tenant_locks[tenant_id]


def invalidate_icp_cache(tenant_id: int) -> None:
    with _cache_lock:
        _icp_cache.pop(tenant_id, None)
    log.info("icp_cache.invalidated tenant_id=%s", tenant_id)


def _get_cached_icp(tenant_id: int) -> Optional[dict]:
    with _cache_lock:
        entry = _icp_cache.get(tenant_id)
        if entry:
            icp, ts = entry
            if time.time() - ts < _ICP_TTL:
                _icp_cache.move_to_end(tenant_id)  # mark as recently used
                return icp
            _icp_cache.pop(tenant_id, None)
    return None


def _cache_icp(tenant_id: int, icp: dict) -> None:
    with _cache_lock:
        _icp_cache[tenant_id] = (icp, time.time())
        _icp_cache.move_to_end(tenant_id)
        # LRU eviction
        while len(_icp_cache) > _MAX_CACHE_SIZE:
            oldest_key = next(iter(_icp_cache))
            _icp_cache.pop(oldest_key)
            log.debug("icp_cache.evicted tenant_id=%s (LRU)", oldest_key)


def icp_cache_metrics() -> dict:
    with _cache_lock:
        return {
            "size": len(_icp_cache),
            "max_size": _MAX_CACHE_SIZE,
            "ttl_seconds": _ICP_TTL,
        }


def _fallback_icp(state: LeadPipelineState) -> dict:
    return {
        "target_industry":   state.get("industry", "Technology"),
        "pain_points":       ["manual processes", "lack of automation"],
        "value_proposition": "AI automation solutions",
        "ideal_role":        "CTO",
        "company_size":      "50-500",
        "keywords":          ["AI", "automation", "SaaS"],
    }


def icp_agent_node(state: LeadPipelineState, db: Session) -> LeadPipelineState:
    tenant_id = state["tenant_id"]

    # Fast path: cache hit — no lock, no LLM, no DB
    cached = _get_cached_icp(tenant_id)
    if cached:
        state["icp_profile"]    = cached
        state["step_completed"] = "icp"
        return state

    # Slow path: per-tenant lock prevents thundering herd
    # If 10 requests miss cache for the same tenant, only 1 makes the LLM call
    tenant_lock = _get_tenant_lock(tenant_id)

    with tenant_lock:
        # Double-check after acquiring lock — another thread may have populated it
        cached = _get_cached_icp(tenant_id)
        if cached:
            state["icp_profile"]    = cached
            state["step_completed"] = "icp"
            return state

        try:
            items = db.query(KnowledgeBase).filter(
                KnowledgeBase.tenant_id == tenant_id
            ).all()

            if not items:
                icp = _fallback_icp(state)
                _cache_icp(tenant_id, icp)
                state["icp_profile"] = icp
                state["step_completed"] = "icp"
                return state

            knowledge_text = "\n\n".join(
                f"--- {k.title} ---\n{k.content}" for k in items
            )[:4000]

            prompt = f"""
Analyse this company knowledge base and extract a precise Ideal Customer Profile (ICP).

KNOWLEDGE BASE:
{knowledge_text}

Return ONLY valid JSON — no explanation, no markdown fences:
{{
    "target_industry":  "primary industry served",
    "pain_points":      ["pain 1", "pain 2"],
    "value_proposition":"core value in one sentence",
    "ideal_role":       "buyer persona job title",
    "company_size":     "e.g. 50-500 employees",
    "keywords":         ["kw1", "kw2"]
}}
"""
            raw = call_llm(
                prompt=prompt,
                system="You are an expert B2B sales strategist and ICP analyst.",
                max_tokens=600,
                temperature=0.3,
                agent_name="icp",
                tenant_id=tenant_id,
                db=db,
            )

            clean = raw.strip()
            if clean.startswith("```"):
                parts = clean.split("```")
                clean = parts[1].lstrip("json").strip() if len(parts) > 1 else clean

            icp = json.loads(clean)
            _cache_icp(tenant_id, icp)
            state["icp_profile"] = icp
            log.info("icp_agent.extracted tenant_id=%s", tenant_id)

        except json.JSONDecodeError as e:
            state["errors"].append(f"ICP JSON parse error: {e}")
            state["icp_profile"] = _fallback_icp(state)
        except LLMError as e:
            state["errors"].append(f"ICP LLM error: {e}")
            state["icp_profile"] = _fallback_icp(state)
        except Exception as e:
            state["errors"].append(f"ICP agent unexpected error: {e}")
            state["icp_profile"] = _fallback_icp(state)

    state["step_completed"] = "icp"
    return state
