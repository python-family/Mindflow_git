# Situator Context Orchestrator (FastMCP)

Substitui o workflow n8n `MCP Kravi Situator` (9 micro-tools expostas diretamente ao LLM) por **3 tools compostas** com cache server-side e JSON enxuto:

| Tool Orquestrada | Substitui | Economia |
|---|---|---|
| `resolver_morador` | `getUserByPhone`, `getUserByCPF`, `getUserByEmail`, `getUserBySelectedOption` | Cacheia `multipleUserOptions` no servidor (TTL 30 min) — o LLM não reenvia texto bruto |
| `listar_areas_agendamento` | `getSchedulingAreaOptions` | Cacheia `areaOptions` por `(account_id, user_id)` (TTL 10 min) |
| `criar_agendamento_completo` | `getSchedulingAreaId` + `createScheduling` + `addPersonToScheduling` | **3 chamadas em 1 única volta do LLM** |

`loadSituatorAccounts` foi **removida do MCP** (não fica mais exposta ao LLM) e movida para `POST /admin/reload-accounts` (protegida por `X-Admin-Key`).

## Deploy no EasyPanel

1. Criar um novo App no EasyPanel apontando para a pasta `situator_mcp_orchestrator` (build via `Dockerfile`).
2. Configurar as variáveis de ambiente (ver `.env.example`):
   - `SITUATOR_API_URL=https://iatize.swift.tec.br`
   - `SITUATOR_API_KEY=<mesma x-api-key usada no n8n>`
   - `ADMIN_API_KEY=<token forte>`
   - `PORT=8090`
3. Após subir, a URL SSE do MCP será:
   ```
   https://<seu-dominio-easypanel>/sse
   ```
4. Testar health check: `GET https://<seu-dominio-easypanel>/health`.
5. No Supabase Master (`client_configurations`), atualizar `mcp_urls` dos clientes Kravi (`client_id` `7` e `8`), trocando `https://n8n-mcp.mindflow-ia.com/mcp/mcp-kravi-iatize` pela nova URL `/sse`.
