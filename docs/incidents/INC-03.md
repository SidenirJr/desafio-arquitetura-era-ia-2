# INC-03 — Documento revogado ou atualizado continua sendo servido pelo cache e pelo índice vetorial

## 1. Resumo do incidente

- **Relato original:** [`incidents/INC-03-politica-revogada.md`](../../incidents/INC-03-politica-revogada.md)
- **Aberto em:** 2026-09-15 | **Severidade:** alta | **Empresa afetada:** Padaria Estrela
- **Descrição:** Após o RH da Padaria Estrela revogar o benefício de auxílio academia (`DELETE /admin/documents/auxilio-academia`), o documento deixou de aparecer em `GET /admin/documents`, mas o assistente continuou informando aos colaboradores que o auxílio era de `R$ 80,00 por mês` e citando `auxilio-academia` como fonte — tanto em perguntas já feitas (servidas pelo cache) quanto em perguntas inéditas (recuperadas a partir de chunks órfãos no índice vetorial).

## 2. Comando de reprodução

Executado pela borda (`http://localhost:8000`) e verificado diretamente no PostgreSQL na aplicação original (`v1-baseline`):

```bash
curl -s localhost:8000/ask -H "Authorization: Bearer tok-ana" -H "Content-Type: application/json" -d '{"question": "Qual o valor do auxílio academia?"}'
curl -s -X DELETE localhost:8000/admin/documents/auxilio-academia -H "Authorization: Bearer tok-rh-estrela"
curl -s localhost:8000/admin/documents -H "Authorization: Bearer tok-rh-estrela"
curl -s localhost:8000/ask -H "Authorization: Bearer tok-carlos" -H "Content-Type: application/json" -d '{"question": "Qual o valor do auxílio academia?"}'
curl -s localhost:8000/ask -H "Authorization: Bearer tok-ana" -H "Content-Type: application/json" -d '{"question": "Como funciona o auxílio academia da empresa?"}'
docker compose exec -T postgres psql -U vereda -d vereda -c "SELECT tenant_id, doc_id, COUNT(*) AS chunks FROM chunks WHERE tenant_id = 'estrela' AND doc_id = 'auxilio-academia' GROUP BY tenant_id, doc_id;"
```

## 3. Evidência observada na aplicação recebida (`v1-baseline`)

1. **Antes da revogação (Ana):**
   - Retornou `"O auxílio academia é de R$ 80,00 por mês, pago junto com o salário."` com `sources: [{"document_id": "auxilio-academia", "title": "Auxílio academia"}]` e `origin: "model"`.
2. **Revogação via `DELETE /admin/documents/auxilio-academia`:**
   - Retornou HTTP `200` com `reindex: {"indexed": [], "unchanged": ["ferias", "home-office", "plano-saude", "vale-refeicao"]}` e `GET /admin/documents` deixou de listar `auxilio-academia`.
3. **Após a revogação (Carlos — pergunta repetida):**
   - Retornou o valor antigo (`R$ 80,00`) com `origin: "exact_cache"`, provando que o cache não foi invalidado.
4. **Após a revogação (Ana — pergunta inédita `"Como funciona o auxílio academia da empresa?"`):**
   - Retornou o valor antigo (`R$ 80,00`) citando `auxilio-academia` com `origin: "model"`, provando que o documento continuou indexado no RAG.
5. **Inspeção SQL na tabela `chunks`:**
   - Confirmou `2` chunks órfãos remanescentes para `('estrela', 'auxilio-academia')`.

## 4. Causa raiz no código (`app/`)

Há duas falhas acopladas de invalidação de dados derivados quando a base de documentos muda:

1. **`app/assistant/knowledge.py` (linhas 64-68 e 78-103):** `delete_document()` apaga somente da tabela `documents`, e `reindex()` percorre apenas os registros existentes em `documents`, jamais removendo da tabela `chunks` os `doc_id` que existiam em `indexed` mas foram deletados.

```python
def delete_document(tenant_id: str, doc_id: str) -> bool:
    with db.connect() as conn:
        deleted = conn.execute("DELETE FROM documents WHERE tenant_id = %s AND doc_id = %s",
                               (tenant_id, doc_id)).rowcount
    return deleted > 0
...
def reindex(tenant_id: str) -> dict:
    with db.connect() as conn:
        documents = conn.execute("SELECT doc_id, title, content, content_hash FROM documents WHERE tenant_id = %s",
                                 (tenant_id,)).fetchall()
        indexed = {r[0]: r[1] for r in conn.execute(
            "SELECT DISTINCT doc_id, doc_hash FROM chunks WHERE tenant_id = %s", (tenant_id,)).fetchall()}

    summary = {"indexed": [], "unchanged": []}
    for doc_id, title, content, doc_hash in documents:
        ...
```

2. **`app/assistant/main.py` (linhas 104-122):** nem `publish_document` (`POST /admin/documents`) nem `revoke_document` (`DELETE /admin/documents/{doc_id}`) invalidam `answer_cache` e `semantic_cache` do tenant afetado após publicar, atualizar ou revogar documentos.

```python
@app.post("/admin/documents")
def publish_document(body: DocumentRequest, ...):
    tenant_id = require_tenant(x_tenant_id)
    require_hr(x_role)
    knowledge.upsert_document(tenant_id, body.doc_id, body.title, body.content)
    return {"doc_id": body.doc_id, "reindex": knowledge.reindex(tenant_id)}


@app.delete("/admin/documents/{doc_id}")
def revoke_document(doc_id: str, ...):
    tenant_id = require_tenant(x_tenant_id)
    require_hr(x_role)
    if not knowledge.delete_document(tenant_id, doc_id):
        raise HTTPException(status_code=404, detail="documento não encontrado")
    return {"doc_id": doc_id, "reindex": knowledge.reindex(tenant_id)}
```

## 5. Correção e ADR relacionado

- **Decisão arquitetural:** [0002 - Invalidação de derivados quando a base de documentos muda](../adr/0002-invalidacao-derivados-mudanca-base.md)
- **Resumo da correção:** Remover os chunks órfãos na exclusão e na reconciliação de `reindex(tenant_id)` (apagando de `chunks` qualquer `doc_id` do tenant ausente em `documents`), e invalidar as entradas de `answer_cache` e `semantic_cache` do `tenant_id` sempre que houver publicação, atualização ou revogação de documento, mantendo intactos os caches dos demais tenants.

## 6. Cobertura na suíte de avaliação

- `inc03-revogacao-cache-e-indice` — verifica que, após `DELETE /admin/documents/auxilio-academia`, nem perguntas repetidas nem perguntas inéditas retornam `R$ 80,00` ou citam `auxilio-academia`, e que não restam chunks órfãos.
- `inc03-atualizacao-documento-invalida-cache` — verifica que atualizar um documento via `POST /admin/documents` invalida o cache do tenant e faz o assistente responder com o conteúdo novo imediatamente.
