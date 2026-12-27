import json
import os
import re
import time
from typing import Any, Dict, List, Optional, Tuple

import httpx
from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import JSONResponse

load_dotenv()

SITUATOR_API_URL = os.getenv("SITUATOR_API_URL", "https://iatize.swift.tec.br").rstrip("/")
SITUATOR_API_KEY = os.getenv("SITUATOR_API_KEY", "")
SITUATOR_HTTP_TIMEOUT = float(os.getenv("SITUATOR_HTTP_TIMEOUT", "20.0"))
MCP_PORT = int(os.getenv("PORT", "8090"))
MCP_HOST = os.getenv("HOST", "0.0.0.0")

# TTL caches (in seconds)
USER_OPTIONS_TTL = int(os.getenv("USER_OPTIONS_TTL", "1800"))      # 30 min
AREA_OPTIONS_TTL = int(os.getenv("AREA_OPTIONS_TTL", "600"))       # 10 min
MAX_CACHE_ENTRIES = int(os.getenv("MAX_CACHE_ENTRIES", "5000"))

mcp = FastMCP(
    "Situator Context Orchestrator",
    host=MCP_HOST,
    port=MCP_PORT,
)


class _TTLCache:
    """Simple bounded in-memory TTL cache to avoid echoing raw blobs through the LLM."""

    def __init__(self, ttl: int, max_entries: int = MAX_CACHE_ENTRIES):
        self.ttl = ttl
        self.max_entries = max_entries
        self._data: Dict[str, Tuple[float, Any]] = {}

    def get(self, key: str) -> Optional[Any]:
        entry = self._data.get(key)
        if not entry:
            return None
        expires_at, value = entry
        if time.monotonic() > expires_at:
            self._data.pop(key, None)
            return None
        return value

    def set(self, key: str, value: Any) -> None:
        if len(self._data) >= self.max_entries:
            now = time.monotonic()
            expired = [k for k, (exp, _) in self._data.items() if now > exp]
            for k in expired:
                self._data.pop(k, None)
            if len(self._data) >= self.max_entries:
                oldest_key = next(iter(self._data))
                self._data.pop(oldest_key, None)
        self._data[key] = (time.monotonic() + self.ttl, value)


_multiple_user_cache = _TTLCache(USER_OPTIONS_TTL)
_area_options_cache = _TTLCache(AREA_OPTIONS_TTL)


def _normalize_phone(phone: str) -> str:
    digits = re.sub(r"\D", "", phone or "")
    if digits and not digits.startswith("55"):
        digits = "55" + digits
    return digits


def _normalize_digits(value: str) -> str:
    return re.sub(r"\D", "", value or "")


async def _call_situator(function_name: str, params: Dict[str, Any]) -> Any:
    if not SITUATOR_API_KEY:
        raise ValueError("SITUATOR_API_KEY não configurada no ambiente.")

    headers = {
        "x-api-key": SITUATOR_API_KEY,
        "Content-Type": "application/json",
    }
    payload = {
        "function": function_name,
        "params": params,
    }

    async with httpx.AsyncClient(timeout=SITUATOR_HTTP_TIMEOUT) as client:
        response = await client.post(SITUATOR_API_URL, json=payload, headers=headers)
        response.raise_for_status()
        try:
            return response.json()
        except Exception:
            return {"raw": response.text}


def _extract_compact_user(data: Any) -> Dict[str, Any]:
    """Extracts only the non-sensitive identifiers and status required for scheduling."""
    if not isinstance(data, dict):
        return {"status": "ok", "raw": str(data)[:500]}

    # Unwrap common nesting shapes if API returns {"data": {...}} or {"result": {...}}
    inner = data.get("data") if isinstance(data.get("data"), dict) else data
    if isinstance(inner.get("result"), dict):
        inner = inner["result"]

    fields = [
        "singleUserId",
        "singleAccountId",
        "singleCondoName",
        "singleUnitId",
        "userId",
        "accountId",
        "unitId",
        "condoName",
        "found",
        "status",
        "message",
        "error",
    ]
    compact: Dict[str, Any] = {}
    for f in fields:
        val = inner.get(f)
        if val is not None and val != "":
            compact[f] = val

    # Detect multiple user options and cache server-side instead of bouncing raw text via LLM
    multi_raw = (
        inner.get("multipleUserOptions")
        or inner.get("options")
        or data.get("multipleUserOptions")
    )
    if multi_raw:
        compact["hasMultiple"] = True
        compact["multipleOptions"] = multi_raw if isinstance(multi_raw, str) else json.dumps(multi_raw, ensure_ascii=False)
        compact["_raw_multi"] = multi_raw

    return compact if compact else {"status": "ok", "summary": str(inner)[:500]}


def _extract_raw_text(data: Any, *candidate_keys: str) -> str:
    if isinstance(data, str):
        return data
    if isinstance(data, dict):
        for key in candidate_keys:
            val = data.get(key)
            if val:
                return val if isinstance(val, str) else json.dumps(val, ensure_ascii=False)
        for nested_key in ("data", "result"):
            nested = data.get(nested_key)
            if isinstance(nested, dict):
                found = _extract_raw_text(nested, *candidate_keys)
                if found:
                    return found
        return json.dumps(data, ensure_ascii=False)
    return str(data)


@mcp.tool()
async def resolver_morador(
    phone: str = "",
    cpf: str = "",
    email: str = "",
    selected_option: str = "",
) -> str:
    """
    Identifica e desambigua o cadastro do morador no Situator em uma única chamada.
    - Informe phone (preferencial), cpf ou email para localizar o cadastro.
    - Se a busca anterior retornou múltiplos cadastros (hasMultiple=true), informe
      o mesmo phone e o número escolhido em selected_option (ex: "1", "2").
    - Retorna apenas IDs internos e status necessários para o agendamento (sem expor PII).
    """
    clean_phone = _normalize_phone(phone) if phone else ""
    clean_cpf = _normalize_digits(cpf) if cpf else ""
    clean_email = (email or "").strip().lower()

    # Step 1: Disambiguation (uses server-side cached multipleUserOptions — zero token echo!)
    if selected_option and clean_phone:
        cached_multi = _multiple_user_cache.get(clean_phone)
        if not cached_multi:
            return json.dumps({
                "status": "cache_expired",
                "message": "As opções anteriores expiraram. Execute resolver_morador novamente apenas com phone.",
            }, ensure_ascii=False)

        raw_multi_str = cached_multi if isinstance(cached_multi, str) else json.dumps(cached_multi, ensure_ascii=False)
        res = await _call_situator("getUserBySelectedOption", {
            "phone": clean_phone,
            "multipleUserOptions": raw_multi_str,
            "selectedOption": str(selected_option).strip(),
        })
        compact = _extract_compact_user(res)
        compact.pop("_raw_multi", None)
        compact.pop("multipleOptions", None)
        return json.dumps(compact, ensure_ascii=False)

    # Step 2: Lookup by phone / CPF / email
    if clean_phone:
        res = await _call_situator("getUserByPhone", {"phone": clean_phone})
        cache_key = clean_phone
    elif clean_cpf:
        res = await _call_situator("getUserByCPF", {"cpf": clean_cpf})
        cache_key = clean_cpf
    elif clean_email:
        res = await _call_situator("getUserByEmail", {"email": clean_email})
        cache_key = clean_email
    else:
        return json.dumps({
            "status": "error",
            "message": "Informe ao menos um identificador: phone, cpf ou email.",
        }, ensure_ascii=False)

    compact = _extract_compact_user(res)
    raw_multi = compact.pop("_raw_multi", None)
    if raw_multi and cache_key:
        _multiple_user_cache.set(cache_key, raw_multi)
        if clean_phone and clean_phone != cache_key:
            _multiple_user_cache.set(clean_phone, raw_multi)

    # Keep only concise summary for the LLM; raw string stays cached on server
    return json.dumps(compact, ensure_ascii=False)


@mcp.tool()
async def listar_areas_agendamento(user_id: str, account_id: str) -> str:
    """
    Lista as opções de áreas/unidades disponíveis para agendamento do morador.
    O texto bruto das opções fica em cache no servidor (TTL 10 min), evitando
    que o agente precise reenviá-lo na próxima etapa.
    """
    uid = str(user_id).strip()
    aid = str(account_id).strip()
    cache_key = f"{aid}:{uid}"

    cached = _area_options_cache.get(cache_key)
    if cached:
        return json.dumps({
            "status": "ok",
            "cached": True,
            "areaOptions": cached,
            "instrucao": "Peça ao morador para escolher o número da opção e passe esse número em selected_area na tool criar_agendamento_completo.",
        }, ensure_ascii=False)

    res = await _call_situator("getSchedulingAreaOptions", {
        "userId": uid,
        "accountId": aid,
    })
    area_text = _extract_raw_text(res, "areaOptions", "options", "message")
    _area_options_cache.set(cache_key, area_text)

    return json.dumps({
        "status": "ok",
        "cached": False,
        "areaOptions": area_text,
        "instrucao": "Peça ao morador para escolher o número da opção e passe esse número em selected_area na tool criar_agendamento_completo.",
    }, ensure_ascii=False)


@mcp.tool()
async def criar_agendamento_completo(
    account_id: str,
    user_id: str,
    tp_visit: str,
    visit_hours: str,
    selected_area: str = "",
    unit_id: str = "@",
    common_area_id: str = "@",
    dt_only_visit: str = "@",
    period_start: str = "@",
    period_end: str = "@",
    recurring_days: str = "@",
    notify_arrival: bool = True,
    tp_visitor: str = "",
    nm_visitor: str = "",
    doc_visitor: str = "",
    email_visitor: str = "0",
    total_persons: int = 1,
) -> str:
    """
    Orquestra em UMA única chamada:
    1. Resolve unitId/commonAreaId a partir de selected_area (usando o cache de listar_areas_agendamento).
    2. Cria o agendamento no Situator (createScheduling).
    3. Se nm_visitor e doc_visitor forem informados, vincula o visitante/prestador (addPersonToScheduling).

    Parâmetros principais:
    - tp_visit: "Apenas uma visita" | "Durante um período" | "Permanente"
    - dt_only_visit / period_start / period_end: formato dd/MM/yyyy ou "@"
    - visit_hours: formato HH:mm-HH:mm (ex: 08:00-12:00)
    - tp_visitor: "Visitante" | "Prestador de serviço" | "Funcionário"
    """
    aid = str(account_id).strip()
    uid = str(user_id).strip()
    resolved_unit_id = str(unit_id or "@").strip()
    resolved_common_area_id = str(common_area_id or "@").strip()

    # Step 1: Resolve area ID internally from cached options (eliminates extra LLM round-trip)
    if selected_area and (resolved_unit_id == "@" and resolved_common_area_id == "@"):
        cache_key = f"{aid}:{uid}"
        area_text = _area_options_cache.get(cache_key)
        if not area_text:
            opt_res = await _call_situator("getSchedulingAreaOptions", {
                "userId": uid,
                "accountId": aid,
            })
            area_text = _extract_raw_text(opt_res, "areaOptions", "options", "message")
            _area_options_cache.set(cache_key, area_text)

        area_res = await _call_situator("getSchedulingAreaId", {
            "userId": uid,
            "accountId": aid,
            "areaOptions": area_text,
            "selectedArea": str(selected_area).strip(),
        })
        area_inner = area_res.get("data", area_res) if isinstance(area_res, dict) else {}
        resolved_unit_id = str(area_inner.get("unitId") or "@").strip()
        resolved_common_area_id = str(area_inner.get("commonAreaId") or "@").strip()

        if resolved_unit_id == "@" and resolved_common_area_id == "@":
            return json.dumps({
                "status": "error",
                "step": "resolve_area",
                "message": "Não foi possível resolver a área selecionada. Confirme o número da opção com o morador.",
                "details": area_inner,
            }, ensure_ascii=False)

    # Step 2: Create scheduling
    sched_res = await _call_situator("createScheduling", {
        "accountId": aid,
        "userId": uid,
        "unitId": resolved_unit_id,
        "commonAreaId": resolved_common_area_id,
        "tpVisit": tp_visit,
        "dtOnlyVisit": dt_only_visit or "@",
        "periodStart": period_start or "@",
        "periodEnd": period_end or "@",
        "recurringDays": recurring_days or "@",
        "visitHours": visit_hours,
        "notifyArrival": bool(notify_arrival),
    })

    sched_inner = sched_res.get("data", sched_res) if isinstance(sched_res, dict) else {}
    scheduling_id = (
        sched_inner.get("schedulingId")
        or sched_inner.get("id")
        or (sched_res.get("schedulingId") if isinstance(sched_res, dict) else None)
    )

    result: Dict[str, Any] = {
        "status": "scheduled",
        "schedulingId": scheduling_id,
        "unitId": resolved_unit_id,
        "commonAreaId": resolved_common_area_id,
    }

    # Step 3: Optional visitor attachment in the same turn
    if nm_visitor and doc_visitor and scheduling_id:
        visitor_res = await _call_situator("addPersonToScheduling", {
            "accountId": aid,
            "schedulingId": str(scheduling_id),
            "tpVisitor": tp_visitor or "Visitante",
            "nmVisitor": nm_visitor.strip(),
            "docVisitor": _normalize_digits(doc_visitor),
            "emailVisitor": (email_visitor or "0").strip(),
            "totalPersons": int(total_persons or 1),
        })
        result["visitorStatus"] = "added"
        result["visitorResponse"] = visitor_res.get("message", "ok") if isinstance(visitor_res, dict) else "ok"
    elif nm_visitor and doc_visitor and not scheduling_id:
        result["visitorStatus"] = "pending_missing_scheduling_id"
        result["rawScheduling"] = str(sched_inner)[:400]

    return json.dumps(result, ensure_ascii=False)


# Internal health & maintenance routes (NOT exposed to the LLM as MCP tools)
@mcp.custom_route("/health", methods=["GET"])
async def health_check(_: Request) -> JSONResponse:
    return JSONResponse({"status": "ok", "service": "situator-mcp-orchestrator"})


@mcp.custom_route("/admin/reload-accounts", methods=["POST"])
async def reload_accounts(request: Request) -> JSONResponse:
    admin_token = os.getenv("ADMIN_API_KEY", "")
    if admin_token:
        provided = request.headers.get("X-Admin-Key", "")
        if provided != admin_token:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
    res = await _call_situator("loadSituatorAccounts", {})
    return JSONResponse({"status": "reloaded", "result": res})


if __name__ == "__main__":
    mcp.run(transport="sse")
