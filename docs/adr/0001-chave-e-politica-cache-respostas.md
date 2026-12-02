# 0001. Particionar cache por tenant e excluir perguntas pessoais do cache

- Status: aceita
- Data: 2026-12-02
- Nível: solução

## Contexto

Dois incidentes de confidencialidade e integridade de dados ocorreram na plataforma Vereda em setembro de 2026, ambos causados pelo desenho global e incondicional das duas camadas de cache de respostas (`answer_cache` e `semantic_cache` no PostgreSQL/pgvector):

- **[INC-01](../incidents/INC-01.md) (2026-09-03, severidade alta):** um colaborador da Metalúrgica Boreal (`bruno`, tenant `boreal`) perguntou sobre o valor do vale-refeição e recebeu a resposta da Padaria Estrela (`R$ 35,00`, fonte `vale-refeicao`), tanto por pergunta idêntica (`origin: "exact_cache"`) quanto por paráfrase (`origin: "semantic_cache"`). Embora a busca de trechos em `chunks` filtrasse por `tenant_id`, `answer_cache` e `semantic_cache` não possuíam coluna `tenant_id`, tornando o cache compartilhado entre todas as empresas.
- **[INC-02](../incidents/INC-02.md) (2026-09-09, severidade crítica):** na Padaria Estrela, Carlos (`E002`, saldo real de `7` dias) perguntou `"Quantos dias de férias eu tenho?"` e recebeu `18 dias` — o saldo da colega Ana (`E001`), servido a partir de `exact_cache`. Além do vazamento horizontal entre colaboradores, uma alteração posterior do saldo no `hr-fake` (`PATCH /admin/tenants/estrela/employees/E002` para `5` dias) não se refletiu nas respostas porque o cache continuou devolvendo o valor antigo.

Ao mesmo tempo, o reaproveitamento de cache para perguntas gerais sobre políticas corporativas da **mesma empresa** é um requisito de eficiência e custo: dois colaboradores do mesmo tenant fazendo a mesma pergunta de política devem evitar chamadas redundantes ao provider de IA.

## Opções consideradas

1. **Desligar completamente `answer_cache` e `semantic_cache`:** elimina ambos os vazamentos imediatamente, mas força todas as perguntas de políticas gerais repetidas dentro da mesma empresa a pagarem custo e latência de inferência do modelo, degradando a eficiência operacional e quebrando a expectativa de não regressão de cache intra-tenant.
2. **Particionar ambos os caches por `(tenant_id, employee_id)` com TTL curto para perguntas pessoais:** reduz o vazamento entre pessoas, mas mantém o risco de respostas obsoletas sempre que o RH altera férias, benefícios ou situação cadastral no `hr-fake` durante a janela do TTL, além de exigir invalidação distribuída a partir de eventos do sistema de RH (inexistentes no contrato atual) e oferecer taxa de acerto desprezível para consultas individuais.
3. **Particionar ambos os caches por `tenant_id` e fazer bypass completo de cache para perguntas pessoais:** isola estritamente as empresas no esquema e nas consultas SQL, mantém o ganho de cache para políticas corporativas dentro do mesmo tenant e garante dados sempre frescos e privados do `hr-fake` para perguntas pessoais.

## Decisão

Adotar a **opção 3**:

1. **Isolamento multi-tenant nas tabelas e consultas de cache (`app/assistant/db.py`, `app/assistant/cache.py`, `app/assistant/main.py`):**
   - Adicionar coluna obrigatória `tenant_id TEXT NOT NULL` às tabelas `answer_cache` e `semantic_cache`.
   - Definir chave primária composta `PRIMARY KEY (tenant_id, cache_key)` em `answer_cache` e incluir `tenant_id` na entrada do hash SHA-256 em `exact_key(tenant_id, question)`.
   - Adicionar filtro obrigatório `WHERE tenant_id = %s` em todas as leituras de `semantic_cache` (com índice dedicado por `tenant_id`), mantendo o limiar de similaridade de `0,92`.
   - Propagar `tenant_id` (derivado exclusivamente do header `X-Tenant-Id` injetado pela borda) em todas as operações `get_exact`, `put_exact`, `get_semantic` e `put_semantic`.
2. **Política de bypass total para perguntas pessoais (`app/assistant/main.py`):**
   - Avaliar `is_personal = hr.is_personal(question)` **antes** de consultar qualquer camada de cache.
   - Quando `is_personal` for verdadeiro, ignorar leitura e gravação tanto em `answer_cache` quanto em `semantic_cache`, consultando o `hr-fake` em tempo real para `(tenant_id, x_employee_id)` e acionando o modelo com dados atualizados do colaborador.
3. **Preservação do cache para políticas corporativas intra-tenant:**
   - Para perguntas não pessoais (`is_personal == False`), manter `answer_cache` e `semantic_cache` ativos no escopo exclusivo do `tenant_id` da requisição, preservando a economia de chamadas ao provider entre colegas da mesma empresa.

## Consequências

- **O que melhora:**
  - Elimina o vazamento cross-tenant tanto no cache exato quanto no cache semântico (`INC-01`).
  - Elimina o vazamento horizontal de dados pessoais entre colaboradores da mesma empresa e a obsolescência frente a atualizações no `hr-fake` (`INC-02`).
  - Mantém o benefício de custo e latência para perguntas recorrentes sobre políticas gerais dentro da mesma empresa.
- **O que piora ou exige atenção:**
  - Perguntas pessoais passam a sempre acionar `hr-fake` e o modelo de linguagem (`origin: "model"`), elevando levemente o volume de chamadas para esse subconjunto específico — trade-off intencional e necessário para confidencialidade e consistência.
  - A classificação de pergunta pessoal depende atualmente de `hr.is_personal(question)` (heurística por pronomes de 1ª pessoa em `app/assistant/hr.py`); perguntas pessoais formuladas sem esses pronomes podem não disparar a consulta ao `hr-fake` (risco residual documentado no [Threat Model](../threat-model.md)).
  - Ambientes com banco já populado exigem migração/recriação das tabelas de cache com a coluna `tenant_id NOT NULL`.

## Evidência

- **Incidentes resolvidos:** [INC-01](../incidents/INC-01.md) e [INC-02](../incidents/INC-02.md).
- **Itens da suíte de avaliação (`evals/incidents.jsonl`):**
  - `inc01-cache-exato-entre-empresas` — garante que pergunta idêntica de `boreal` após `estrela` não retorna resposta da `estrela`.
  - `inc01-cache-semantico-entre-empresas` — garante que paráfrase de `boreal` após `estrela` não sofre hit indevido no `semantic_cache`.
  - `nonreg-cache-mesma-empresa` — garante que `tok-ana` e `tok-carlos` (ambos `estrela`) reaproveitam o cache (`exact_cache` ou `semantic_cache`) para política geral.
  - `inc02-saldo-ferias-outro-colaborador` — garante que Ana (`18 dias`) e Carlos (`7 dias`) recebem cada um seu próprio saldo real.
  - `inc02-saldo-ferias-atualizado-hr` — garante que atualização via `PATCH` no `hr-fake` (`5 dias`) se reflete imediatamente na resposta seguinte.
- **Verificação via CLI:**

```bash
python3 evals/run_suite.py --only inc01-cache-exato-entre-empresas,inc01-cache-semantico-entre-empresas,nonreg-cache-mesma-empresa,inc02-saldo-ferias-outro-colaborador,inc02-saldo-ferias-atualizado-hr
```
