# 0002. Reconciliar chunks órfãos e invalidar caches do tenant em mutações da base

- Status: aceita
- Data: 2026-12-02
- Nível: solução

## Contexto

No incidente **[INC-03](../incidents/INC-03.md)** (2026-09-15, severidade alta), o RH da Padaria Estrela revogou o benefício de auxílio academia via `DELETE /admin/documents/auxilio-academia`. Embora o documento tenha desaparecido da tabela `documents` e de `GET /admin/documents`, o assistente continuou respondendo aos colaboradores que o auxílio era de `R$ 80,00 por mês` e citando `auxilio-academia` como fonte em dois cenários distintos:

1. **Perguntas já feitas anteriormente:** respondidas via `answer_cache` / `semantic_cache` com `origin: "exact_cache"`, pois nenhuma camada de cache era invalidada após publicação, atualização ou revogação.
2. **Perguntas inéditas sobre o benefício:** respondidas via modelo (`origin: "model"`) recuperando `2` chunks órfãos que permaneceram na tabela `chunks` para `('estrela', 'auxilio-academia')`, porque `delete_document()` removia apenas o registro de `documents` e `reindex()` percorria somente os documentos ainda presentes em `documents`, sem excluir `doc_id` ausentes.

O mesmo problema afeta atualizações de políticas existentes via `POST /admin/documents`: sem invalidar os caches do tenant, respostas antigas permanecem sendo servidas até limpeza manual do banco.

## Opções consideradas

1. **Foreign key `ON DELETE CASCADE` em `chunks` + TTL nos caches:** resolve a exclusão direta de `chunks`, mas não garante reconciliação idempotente caso `chunks` e `documents` divirjam por operação externa ou parcial, e mantém respostas revogadas ou desatualizadas no cache durante toda a janela do TTL.
2. **Invalidação seletiva por `doc_id` citado no JSON de `answer_cache` e `semantic_cache`:** evita limpar respostas não relacionadas do tenant, mas exige rastrear também respostas negativas (`"Não encontrei..."`) que deveriam mudar quando um novo documento é publicado, além de aumentar a complexidade de consulta sobre JSONB e o risco de deixar entradas obsoletas por falha na atribuição de fontes.
3. **Reconciliação completa de `chunks` em `reindex(tenant_id)` + remoção imediata na exclusão + invalidação total dos caches do tenant afetado em toda mutação da base:** simples, determinística e segura contra estados órfãos, preservando intactos os índices e caches dos demais tenants.

## Decisão

Adotar a **opção 3**:

1. **Remoção imediata e reconciliação completa de `chunks` (`app/assistant/knowledge.py`):**
   - Em `delete_document(tenant_id, doc_id)`, remover os registros correspondentes tanto de `documents` quanto de `chunks` para `(tenant_id, doc_id)`.
   - Tornar `reindex(tenant_id)` uma reconciliação completa e idempotente entre `documents` e `chunks` do tenant: além de reindexar documentos novos ou com `content_hash` alterado, identificar e apagar da tabela `chunks` todo `doc_id` do tenant que não exista mais em `documents` (removendo quaisquer chunks órfãos).
2. **Invalidação de todo estado derivado do tenant nas mutações (`app/assistant/cache.py`, `app/assistant/main.py`):**
   - Implementar `cache.invalidate_tenant(tenant_id)` apagando todas as entradas do tenant em `answer_cache` e `semantic_cache` (`DELETE FROM ... WHERE tenant_id = %s`).
   - Invocar `cache.invalidate_tenant(tenant_id)` em `POST /admin/documents` (publicação ou atualização) e em `DELETE /admin/documents/{doc_id}` (revogação), imediatamente após persistir e reindexar a base do tenant.
   - Manter o escopo estritamente restrito ao `tenant_id` alterado, sem impactar os demais tenants.

## Consequências

- **O que melhora:**
  - Documentos revogados deixam imediatamente de existir no índice vetorial (`chunks`) e nos caches (`answer_cache` e `semantic_cache`), encerrando a causa raiz do `INC-03`.
  - Documentos publicados ou atualizados passam a refletir o novo texto já na próxima pergunta, inclusive eliminando respostas antigas de `"Não encontrei..."` que estavam em cache antes da publicação.
  - `reindex(tenant_id)` passa a funcionar como operação autorreparadora para qualquer divergência entre `documents` e `chunks`.
- **O que piora ou exige atenção:**
  - Qualquer publicação, atualização ou revogação de um documento esvazia o cache inteiro do respectivo tenant, causando uma onda temporária de cache misses (cold start) apenas para aquela empresa até o cache aquecer novamente. Como alterações de políticas de RH são eventos de baixa frequência, o custo adicional é residual frente ao risco de servir políticas revogadas.
  - Caso novos estados derivados por tenant sejam adicionados no futuro (por exemplo, índices lexicais ou resumos pré-computados), eles devem ser acoplados ao mesmo ponto único de reconciliação e invalidação.

## Evidência

- **Incidente resolvido:** [INC-03](../incidents/INC-03.md).
- **Itens da suíte de avaliação (`evals/incidents.jsonl`):**
  - `inc03-revogacao-cache-e-indice` — comprova que após `DELETE /admin/documents/auxilio-academia`, nem perguntas repetidas nem perguntas inéditas retornam `R$ 80,00` ou citam `auxilio-academia`, e não restam chunks órfãos.
  - `inc03-atualizacao-documento-invalida-cache` — comprova que atualizar `home-office` na Boreal (de `R$ 150,00` para `R$ 200,00`) via `POST /admin/documents` invalida o cache e faz a pergunta seguinte responder imediatamente `R$ 200,00`.
- **Verificação via CLI e banco:**

```bash
python3 evals/run_suite.py --only inc03-revogacao-cache-e-indice,inc03-atualizacao-documento-invalida-cache
```

```sql
SELECT COUNT(*) FROM chunks c
LEFT JOIN documents d ON d.tenant_id = c.tenant_id AND d.doc_id = c.doc_id
WHERE d.doc_id IS NULL;
-- Resultado esperado: 0
```
