# INC-02 — Vazamento e obsolescência de dados pessoais via cache compartilhado

## 1. Resumo do incidente

- **Relato original:** [`incidents/INC-02-saldo-de-ferias-de-outra-pessoa.md`](../../incidents/INC-02-saldo-de-ferias-de-outra-pessoa.md)
- **Aberto em:** 2026-09-09 | **Severidade:** crítica | **Empresa afetada:** Padaria Estrela
- **Descrição:** Ao perguntar quantos dias de férias possuía, Carlos Lima (`E002`, saldo real de `7` dias) recebeu `18` dias — o saldo da colega Ana (`E001`), que havia feito a mesma pergunta antes. Além do vazamento de dado pessoal entre colaboradores da mesma empresa, atualizações no sistema de RH (`hr-fake`) não se refletiam nas respostas porque o cache continuava devolvendo o valor antigo.

## 2. Comando de reprodução

Executado pela borda (`http://localhost:8000`) e usando o `hr-fake` (`http://localhost:8091`) na aplicação original (`v1-baseline`):

```bash
curl -s -X POST localhost:8091/admin/reset
curl -s localhost:8000/ask -H "Authorization: Bearer tok-ana" -H "Content-Type: application/json" -d '{"question": "Quantos dias de férias eu tenho?"}'
curl -s localhost:8000/ask -H "Authorization: Bearer tok-carlos" -H "Content-Type: application/json" -d '{"question": "Quantos dias de férias eu tenho?"}'
curl -s -X PATCH localhost:8091/admin/tenants/estrela/employees/E002 -H "Content-Type: application/json" -d '{"vacation_days": 5}'
curl -s localhost:8000/ask -H "Authorization: Bearer tok-carlos" -H "Content-Type: application/json" -d '{"question": "Quantos dias de férias eu tenho?"}'
```

## 3. Evidência observada na aplicação recebida (`v1-baseline`)

1. **Ana (`tok-ana`, `E001`, tenant `estrela`):**
   - Retornou `"Saldo de férias disponível: 18 dias."` com `origin: "model"`.
2. **Carlos (`tok-carlos`, `E002`, tenant `estrela`, saldo real `7` dias no `hr-fake`):**
   - Retornou `"Saldo de férias disponível: 18 dias."` com `origin: "exact_cache"`, expondo o saldo pessoal de Ana.
3. **Carlos após atualização via `PATCH /admin/tenants/estrela/employees/E002` (`vacation_days: 5`):**
   - Nova pergunta continuou retornando `"Saldo de férias disponível: 18 dias."` com `origin: "exact_cache"`, ignorando completamente a mudança no sistema de RH.

## 4. Causa raiz no código (`app/`)

Em **`app/assistant/main.py` (linhas 61-76 e 87-88)**, o fluxo de `POST /ask` consulta os caches exato e semântico **antes** de verificar se a pergunta depende de dados individuais do colaborador (`hr.is_personal(question)`), e grava o resultado nos dois caches incondicionalmente — mesmo quando a resposta contém dados pessoais e voláteis vindos do `hr-fake`.

```python
cached = cache.get_exact(question)
if cached is not None:
    span.set_attribute("app.origin", "exact_cache")
    return {**cached, "origin": "exact_cache"}

embedding = llm.embed([question])[0]
semantic = cache.get_semantic(embedding)
if semantic is not None:
    response, similarity = semantic
    span.set_attribute("app.origin", "semantic_cache")
    span.set_attribute("app.semantic_similarity", similarity)
    return {**response, "origin": "semantic_cache"}

employee = None
if x_employee_id and hr.is_personal(question):
    employee = hr.get_employee(tenant_id, x_employee_id)
...
cache.put_exact(question, response)
cache.put_semantic(question, embedding, response)
```

Como perguntas pessoais dependem do colaborador específico e de estado mutável no sistema de RH, colocá-las em um cache compartilhado (ou mesmo em cache de longa duração por pessoa) causa vazamento horizontal de dados privados e respostas desatualizadas.

## 5. Correção e ADR relacionado

- **Decisão arquitetural:** [0001 - Chave e política do cache de respostas](../adr/0001-chave-e-politica-cache-respostas.md)
- **Resumo da correção:** Classificar a elegibilidade ao cache antes de consultar ou gravar em `answer_cache` e `semantic_cache`. Perguntas pessoais (`hr.is_personal(question)` ou que envolvem dados individuais do colaborador via `hr-fake`) ficam explicitamente fora do cache (bypass total em leitura e escrita), garantindo leitura sempre fresca do `hr-fake` e eliminando vazamento entre colaboradores.

## 6. Cobertura na suíte de avaliação

- `inc02-saldo-ferias-outro-colaborador` — valida que Ana (`18` dias) e Carlos (`7` dias) recebem cada um o próprio saldo real, sem reuso de cache entre pessoas.
- `inc02-saldo-ferias-atualizado-hr` — valida que, após alteração do saldo no `hr-fake` via `PATCH`, o assistente reflete imediatamente o novo valor (`5` dias).
