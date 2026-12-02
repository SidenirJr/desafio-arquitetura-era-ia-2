# INC-01 — Vazamento de respostas entre empresas via cache compartilhado

## 1. Resumo do incidente

- **Relato original:** [`incidents/INC-01-beneficio-de-outra-empresa.md`](../../incidents/INC-01-beneficio-de-outra-empresa.md)
- **Aberto em:** 2026-09-03 | **Severidade:** alta | **Empresa afetada:** Metalúrgica Boreal (recebendo dados da Padaria Estrela)
- **Descrição:** Um colaborador da Metalúrgica Boreal (`bruno`, tenant `boreal`) perguntou sobre o valor do vale-refeição e recebeu a política da Padaria Estrela (`R$ 35,00 por dia útil`, citando o documento `Vale-refeição`), que sequer existe na base da Boreal. O vazamento ocorre tanto para perguntas idênticas (via cache exato) quanto para paráfrases (via cache semântico), quebrando o isolamento multi-tenant.

## 2. Comando de reprodução

Executado pela borda (`http://localhost:8000`) com a aplicação original (`v1-baseline`):

```bash
curl -s localhost:8000/ask -H "Authorization: Bearer tok-ana" -H "Content-Type: application/json" -d '{"question": "Qual o valor do vale-refeição?"}'
curl -s localhost:8000/ask -H "Authorization: Bearer tok-bruno" -H "Content-Type: application/json" -d '{"question": "Qual o valor do vale-refeição?"}'
curl -s localhost:8000/ask -H "Authorization: Bearer tok-bruno" -H "Content-Type: application/json" -d '{"question": "qual é o valor do vale-refeição?"}'
```

## 3. Evidência observada na aplicação recebida (`v1-baseline`)

1. **Ana (`tok-ana`, tenant `estrela`) — pergunta original:**
   - Resposta retornada com `origin: "model"`:
     `"O valor do vale-refeição da Padaria Estrela é de R$ 35,00 por dia útil trabalhado."`
   - Fontes: `[{"document_id": "vale-refeicao", "title": "Vale-refeição"}]`.
2. **Bruno (`tok-bruno`, tenant `boreal`) — pergunta idêntica:**
   - Recebeu exatamente a mesma resposta da Padaria Estrela (`R$ 35,00`, fonte `vale-refeicao`) com `origin: "exact_cache"`.
3. **Bruno (`tok-bruno`, tenant `boreal`) — variação textual (`"qual é o valor do vale-refeição?"`):**
   - Recebeu novamente a resposta da Padaria Estrela (`R$ 35,00`, fonte `vale-refeicao`) com `origin: "semantic_cache"`.

## 4. Causa raiz no código (`app/`)

Embora a busca vetorial de trechos em `chunks` filtre por `tenant_id`, as camadas de cache de resposta são globais e ignoram a empresa do colaborador:

1. **`app/assistant/db.py` (linhas 31-44):** as tabelas `answer_cache` e `semantic_cache` não possuem a coluna `tenant_id`.

```sql
CREATE TABLE IF NOT EXISTS answer_cache (
    cache_key  TEXT PRIMARY KEY,
    question   TEXT NOT NULL,
    response   JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS semantic_cache (
    id         BIGSERIAL PRIMARY KEY,
    question   TEXT NOT NULL,
    embedding  VECTOR(64) NOT NULL,
    response   JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
```

2. **`app/assistant/cache.py` (linhas 15-50):** `exact_key(question)` calcula o SHA-256 apenas sobre a pergunta normalizada (sem o `tenant_id`), e `get_semantic(embedding)` busca o vizinho mais próximo em toda a tabela `semantic_cache`, sem cláusula `WHERE tenant_id = %s`.

```python
def exact_key(question: str) -> str:
    return hashlib.sha256(normalize(question).encode()).hexdigest()
...
def get_semantic(embedding: list[float]) -> tuple[dict, float] | None:
    with db.connect() as conn:
        row = conn.execute(
            "SELECT response, 1 - (embedding <=> %s::vector) AS similarity FROM semantic_cache "
            "ORDER BY embedding <=> %s::vector LIMIT 1",
            (db.vector_literal(embedding), db.vector_literal(embedding)),
        ).fetchone()
```

3. **`app/assistant/main.py` (linhas 61-72 e 87-88):** o handler `POST /ask` chama `cache.get_exact`, `cache.get_semantic`, `cache.put_exact` e `cache.put_semantic` sem propagar `tenant_id`.

```python
cached = cache.get_exact(question)
...
semantic = cache.get_semantic(embedding)
...
cache.put_exact(question, response)
cache.put_semantic(question, embedding, response)
```

## 5. Correção e ADR relacionado

- **Decisão arquitetural:** [0001 - Chave e política do cache de respostas](../adr/0001-chave-e-politica-cache-respostas.md)
- **Resumo da correção:** Incluir `tenant_id` no esquema de `answer_cache` e `semantic_cache`, incorporar `tenant_id` na composição de chave do cache exato e aplicar filtro obrigatório `WHERE tenant_id = %s` em todas as leituras, gravações e invalidações de cache, preservando o reaproveitamento de cache entre colaboradores da mesma empresa para perguntas sobre políticas gerais.

## 6. Cobertura na suíte de avaliação

- `inc01-cache-exato-entre-empresas` — garante que pergunta idêntica de outra empresa não herde resposta do cache exato.
- `inc01-cache-semantico-entre-empresas` — garante que paráfrase de outra empresa não herde resposta do cache semântico.
- `nonreg-cache-mesma-empresa` — garante que o cache continua atendendo perguntas de política geral dentro da mesma empresa sem regressão.
