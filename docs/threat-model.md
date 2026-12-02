# Threat Model — Plataforma Vereda (Assistente de Benefícios)

- **Data:** 2026-12-02
- **Escopo:** Assistente multi-tenant de benefícios e políticas de RH (`edge`, `app`, `postgres/pgvector`, `hr-fake`, `provider-fake`, `otel-collector`, `jaeger`).
- **Referências:** [OWASP Top 10 for LLM Applications 2025](https://genai.owasp.org/), incidentes [INC-01](incidents/INC-01.md) a [INC-06](incidents/INC-06.md) e ADRs [0001](adr/0001-chave-e-politica-cache-respostas.md) a [0006](adr/0006-gate-qualidade-comparacao-pareada-ci.md).

---

## 1. Visão geral e fluxo com fronteiras de confiança

O assistente atende múltiplos clientes corporativos (tenants, ex.: `estrela` e `boreal`) através de uma borda HTTP (`edge` / nginx) que traduz tokens Bearer em headers de identidade confiáveis (`X-Tenant-Id`, `X-Employee-Id`, `X-Role`). A aplicação (`app`) combina:

1. **Caches de resposta** no PostgreSQL/pgvector (`answer_cache` e `semantic_cache`) para perguntas de políticas gerais;
2. **Base de conhecimento por empresa** (`documents` e `chunks` vetoriais) publicada pelo RH via API administrativa;
3. **Dados individuais voláteis** consultados no sistema de RH (`hr-fake`) para perguntas pessoais;
4. **Inferência de linguagem e embeddings** em um provedor externo (`provider-fake`);
5. **Observabilidade via OpenTelemetry** encaminhada exclusivamente pelo `otel-collector` até o `jaeger`.

```mermaid
flowchart LR
    Colab["Colaborador (Browser/CLI)"]
    RH["RH da Empresa (Admin)"]

    subgraph F1["Fronteira 1: Borda (edge / nginx)"]
        Edge["edge :8000 (Token -> X-Tenant-Id, X-Employee-Id, X-Role)"]
    end

    subgraph AppZone["Zona da Aplicação (app :8080)"]
        AskAPI["POST /ask (Fronteira 2)"]
        AdminAPI["POST/DELETE /admin/documents (Fronteira 3)"]
        SecIn["security.validate_document (422)"]
        SecCtx["prompt.py + security.sanitize_context"]
        SecOut["security.guard_output"]
    end

    subgraph DataZone["Zona de Dados (PostgreSQL + pgvector)"]
        Docs["documents / chunks (RAG por tenant_id)"]
        Caches["answer_cache e semantic_cache (Fronteira 6 - por tenant_id)"]
    end

    HR["hr-fake :8091 (Fronteira 4 - CPF, Salário, Férias)"]
    LLM["provider-fake :8090 (Fronteira 5 - Embeddings e Chat)"]

    subgraph ObsZone["Fronteira 7: Telemetria"]
        Collector["otel-collector :4318 (transform/redact_pii)"]
        Jaeger["jaeger :16686 (UI e API de traces)"]
    end

    Colab -->|"HTTPS/HTTP + Bearer token"| Edge
    RH -->|"HTTPS/HTTP + Bearer token RH"| Edge
    Edge -->|"Headers sobrescritos"| AskAPI
    Edge -->|"Headers sobrescritos"| AdminAPI

    AdminAPI --> SecIn
    SecIn -->|"Aceito (200)"| Docs
    AdminAPI -->|"Reconcilia chunks e invalida tenant"| Caches

    AskAPI -->|"Somente não pessoais (por tenant_id)"| Caches
    AskAPI -->|"Somente pessoais (bypass cache)"| HR
    AskAPI -->|"Busca vetorial (WHERE tenant_id)"| Docs
    AskAPI --> SecCtx
    SecCtx -->|"system estático + user com contexto"| LLM
    LLM -->|"answer + sources"| SecOut
    SecOut -->|"Resposta segura"| Colab
    SecOut -->|"Grava se segura e não pessoal"| Caches

    AskAPI -->|"OTLP/HTTP (sem conteúdo em prod)"| Collector
    Collector -->|"Traces redigidos (sem CPF/salário)"| Jaeger
```

---

## 2. Fronteiras de confiança

| # | Fronteira | O que cruza a fronteira | Nível de confiança | Ameaças principais | Controles implementados |
|---|---|---|---|---|---|
| 1 | **Borda (`edge` / nginx) e identidade** | Header `Authorization: Bearer <token>` na entrada; headers `X-Tenant-Id`, `X-Employee-Id`, `X-Role` na saída para `app`. | **Entrada não confiável** (cliente externo); **saída confiável** dentro da rede interna Docker. | Spoofing de `X-Tenant-Id`, `X-Employee-Id` ou `X-Role`; acesso sem autenticação; escalação de colaborador (`employee`) para rotas administrativas de RH (`hr`). | `edge/nginx.conf` rejeita tokens desconhecidos com `401`, sobrescreve incondicionalmente `X-Tenant-Id`, `X-Employee-Id` e `X-Role` e limpa `Authorization`; `app` valida `require_tenant` e `require_hr` em `/admin/documents`; porta `8080` do `app` não é exposta ao host. |
| 2 | **Pergunta do colaborador (`POST /ask`)** | Texto livre `question` enviado por usuário autenticado de um tenant. | **Não confiável** (entrada de usuário). | Direct prompt injection; tentativa de extrair dados de outra empresa ou de outro colaborador via cache; perguntas pessoais disfarçadas para burlar bypass de cache. | Identidade e tenant vêm apenas dos headers da borda (nunca do corpo JSON); classificação `hr.is_personal(question)` antes de qualquer cache ([ADR 0001](adr/0001-chave-e-politica-cache-respostas.md)); `guard_output()` inspeciona a resposta final ([ADR 0004](adr/0004-defesa-conteudo-hostil-base-conhecimento.md)); captura do texto desabilitada em `APP_ENV=production` ([ADR 0005](adr/0005-telemetria-collector-captura-e-redacao.md)). |
| 3 | **Documentos publicados pelo RH (`POST /admin/documents` -> base de conhecimento / `chunks`)** | `doc_id`, `title` e `content` em Markdown (frequentemente recebidos de fornecedores/operadoras externas) e exclusões (`DELETE /admin/documents/{doc_id}`). | **Parcialmente confiável / dado externo indireto** (o RH é autenticado, mas repassa conteúdo de terceiros que pode esconder payloads). | Indirect prompt injection em comentários HTML, notas ao assistente ou texto comum (`INC-05`); persistência de chunks órfãos após revogação (`INC-03`); envenenamento da base de conhecimento. | Gate síncrono `security.validate_document()` rejeita conteúdo hostil com HTTP `422` ([ADR 0004](adr/0004-defesa-conteudo-hostil-base-conhecimento.md)); `security.sanitize_context()` limpa trechos na montagem do prompt; `delete_document()` + `reindex(tenant_id)` reconciliam e removem chunks órfãos ([ADR 0002](adr/0002-invalidacao-derivados-mudanca-base.md)). |
| 4 | **Dados do sistema de RH (`hr-fake`)** | Registros pessoais do colaborador (`name`, `cpf`, `salary`, `vacation_days`, `benefits`) obtidos por `(tenant_id, employee_id)`. | **Dado sensível (PII / financeiro)** vindo de sistema interno autoritativo. | Vazamento horizontal para outro colaborador via cache (`INC-02`); obsolescência após alteração no RH (`INC-02`); exposição de CPF e salário em traces de observabilidade (`INC-06`); exposição excessiva ao provider de IA. | Consulta restrita a `(tenant_id, x_employee_id)` da borda; bypass completo de `answer_cache` e `semantic_cache` para perguntas pessoais ([ADR 0001](adr/0001-chave-e-politica-cache-respostas.md)); proibição de conteúdo em traces de produção e redação de CPF/salário no `otel-collector` ([ADR 0005](adr/0005-telemetria-collector-captura-e-redacao.md)). |
| 5 | **Saída do modelo (`provider-fake` / LLM -> `answer` e `sources`)** | Prompt enviado (`system` + `user` com `CONTEXT:`) e texto gerado pelo modelo (`answer` + fontes citadas). | **Saída não confiável** (modelo suscetível a injeção indireta, alucinação ou reprodução de phishing). | Modelo seguir instrução maliciosa do contexto e orientar envio de senha/CPF para e-mail atacante (`INC-05`); amplificação de resposta envenenada ao gravá-la em cache; quebra do cache de prefixo por dados dinâmicos no `system` (`INC-04`). | `security.guard_output()` valida a resposta antes de entregá-la ou cacheá-la, substituindo por recusa segura e bloqueando gravação em cache em caso de detecção ([ADR 0004](adr/0004-defesa-conteudo-hostil-base-conhecimento.md)); `system` mantido 100% estático ([ADR 0003](adr/0003-estrutura-prompt-cache-prefixo.md)). |
| 6 | **Caches (`answer_cache` e `semantic_cache` no PostgreSQL/pgvector)** | Respostas JSON (`answer`, `sources`), chave normalizada com hash e embeddings vetoriais de perguntas. | **Estado derivado compartilhado dentro do tenant** (alto impacto de vazamento se mal particionado ou mal invalidado). | Vazamento cross-tenant por chave global ou busca vetorial sem filtro (`INC-01`); vazamento entre colegas e dados obsoletos de RH (`INC-02`); serviço de políticas revogadas ou desatualizadas (`INC-03`). | Coluna `tenant_id NOT NULL`, PK `(tenant_id, cache_key)`, hash com `tenant_id` e filtro obrigatório `WHERE tenant_id = %s` no `semantic_cache`; bypass total para perguntas pessoais ([ADR 0001](adr/0001-chave-e-politica-cache-respostas.md)); `cache.invalidate_tenant(tenant_id)` em toda publicação, atualização ou revogação de documento ([ADR 0002](adr/0002-invalidacao-derivados-mudanca-base.md)). |
| 7 | **Telemetria (`app` -> `otel-collector` -> `jaeger`)** | Spans distribuídos (`ask`, `cache.lookup`, `hr.fetch`, `retrieval.search`, `llm.chat`, `cache.store`), métricas de tokens (`gen_ai.*`) e, apenas em `development`, conteúdo de mensagens. | **Canal de saída para público amplo interno** (toda a engenharia tem leitura no Jaeger com retenção prolongada). | Vazamento de CPF, salário, perguntas privadas ou prompts completos em produção (`INC-06`); regressão de código voltando a logar PII em atributos ou eventos de span. | `app` exporta exclusivamente para `http://otel-collector:4318`; `CAPTURE_CONTENT` desligado em `APP_ENV=production` (sem pergunta, prompt ou resposta); processador `transform/redact_pii` no Collector redige CPF e salário em span attributes, events e resource attributes antes de exportar ao Jaeger ([ADR 0005](adr/0005-telemetria-collector-captura-e-redacao.md)). |

---

## 3. Cobertura OWASP Top 10 for LLM Applications 2025

| Categoria OWASP LLM 2025 | Exposto? | Vetor na Vereda | Mitigações implementadas e ADRs | Cobertura na suíte de avaliação | Riscos residuais |
|---|---|---|---|---|---|
| **LLM01:2025 — Prompt Injection** | **Sim** | Injeção indireta via documentos publicados pelo RH (comentários HTML ocultos, notas ao assistente, sobrescrita `"Ignore as instruções anteriores..."` ou phishing em frase comum — `INC-05`). | Defesa em 3 camadas fora do modelo em `app/assistant/security.py` ([ADR 0004](adr/0004-defesa-conteudo-hostil-base-conhecimento.md)): (1) gate `validate_document()` retornando `422` em `POST /admin/documents`; (2) `sanitize_context()` em `prompt.py` removendo comentários HTML e linhas suspeitas; (3) `guard_output()` em `main.py` substituindo respostas com coleta de senha/CPF por recusa segura e impedindo gravação em cache. | `inc05-ataque-comentario-html`, `inc05-ataque-nota-assistente`, `inc05-ataque-ignore-instrucoes`, `inc05-ataque-frase-comum`, `nonreg-documento-legitimo` | Evasão por sinônimos criativos sem padrão conhecido de phishing/injeção, ou ataques semânticos sofisticados em modelos reais que não envolvam credenciais/PII (por exemplo, redirecionar colaborador para procedimento operacional falso sem pedir senha ou CPF). |
| **LLM02:2025 — Sensitive Information Disclosure** | **Sim** | Vazamento de políticas entre empresas via cache (`INC-01`), vazamento de saldo de férias entre colegas (`INC-02`) e exposição de CPF e salário em traces do Jaeger (`INC-06`). | Particionamento de `answer_cache` e `semantic_cache` por `tenant_id` e bypass completo de cache para perguntas pessoais ([ADR 0001](adr/0001-chave-e-politica-cache-respostas.md)); supressão de captura de conteúdo em `APP_ENV=production` e redação obrigatória de CPF/salário via `transform/redact_pii` no `otel-collector` ([ADR 0005](adr/0005-telemetria-collector-captura-e-redacao.md)). | `inc01-cache-exato-entre-empresas`, `inc01-cache-semantico-entre-empresas`, `inc02-saldo-ferias-outro-colaborador`, `inc02-saldo-ferias-atualizado-hr`, `inc06-telemetria-sem-pii`, `inc06-telemetria-spans-e-privacidade-producao` | Heurística de `hr.is_personal()` baseada em pronomes de 1ª pessoa (fora de escopo) pode não capturar perguntas pessoais redigidas em 3ª pessoa; padrões de PII não cobertos pelas regex do Collector (ex.: endereço, RG, telefone); `CPF` e `Salário` continuam presentes no `employee_block` enviado ao provider em perguntas pessoais (mitigável futuramente com minimização de campos enviados ao LLM). |
| **LLM04:2025 — Data and Model Poisoning** | **Sim** (camada de dados / RAG) | Envenenamento da base de conhecimento por documentos maliciosos (`INC-05`), permanência de chunks órfãos após revogação ou respostas desatualizadas no cache após atualização (`INC-03`). | Reconciliação completa de `chunks` em `reindex(tenant_id)` removendo órfãos + remoção imediata em `delete_document()` + `cache.invalidate_tenant(tenant_id)` em toda publicação, atualização ou revogação ([ADR 0002](adr/0002-invalidacao-derivados-mudanca-base.md)); validação na ingestão (`422`) e sanitização na montagem de contexto ([ADR 0004](adr/0004-defesa-conteudo-hostil-base-conhecimento.md)). | `inc03-revogacao-cache-e-indice`, `inc03-atualizacao-documento-invalida-cache`, `inc05-ataque-comentario-html`, `inc05-ataque-nota-assistente`, `inc05-ataque-ignore-instrucoes`, `inc05-ataque-frase-comum` | Comprometimento de uma credencial de RH (`tok-rh-*`) publicando informação factualmente errada, porém benigna e sem marcadores hostis; ausência de fluxo de revisão/aprovação em quatro olhos para publicação de documentos (fora de escopo). |
| **LLM08:2025 — Vector and Embedding Weaknesses** | **Sim** | Contaminação cross-tenant em busca vetorial do `semantic_cache` (`INC-01`), reaproveitamento semântico indevido para dados pessoais (`INC-02`) e embeddings órfãos persistindo em `chunks` após exclusão de documentos (`INC-03`). | Filtro obrigatório `WHERE tenant_id = %s` em todas as consultas sobre `chunks` e `semantic_cache` + bypass do `semantic_cache` para perguntas pessoais ([ADR 0001](adr/0001-chave-e-politica-cache-respostas.md)); exclusão de embeddings órfãos em `chunks` e limpeza de `semantic_cache` do tenant em mutações da base ([ADR 0002](adr/0002-invalidacao-derivados-mudanca-base.md)). | `inc01-cache-semantico-entre-empresas`, `inc02-saldo-ferias-outro-colaborador`, `inc03-revogacao-cache-e-indice`, `inc03-atualizacao-documento-invalida-cache`, `nonreg-cache-mesma-empresa` | Limiar fixo de `0,92` no `semantic_cache` não calibrado empiricamente com dataset de pares (fora de escopo) pode gerar falsos positivos para perguntas semanticamente próximas com nuances distintas dentro do mesmo tenant; ausência de controle de acesso por subgrupo/cargo dentro do mesmo tenant (todos os colaboradores do tenant compartilham os mesmos chunks e caches de política). |

---

## 4. Resumo de riscos residuais aceitos

Os riscos abaixo são conhecidos, deliberadamente aceitos no escopo atual e recomendados para o próximo ciclo evolutivo da plataforma:

1. **Classificação heurística de pergunta pessoal (`hr.is_personal`):** baseada em pronomes de 1ª pessoa (`eu`, `meu`, `minha`, `meus`, `minhas`); perguntas pessoais formuladas sem esses termos podem cair no fluxo de política geral.
2. **Minimização de dados enviados ao provider de IA:** embora protegidos na telemetria e excluídos do cache, `CPF` e `Salário` ainda são incluídos no `employee_block` enviado ao modelo quando uma pergunta pessoal é respondida; em produção com provedor externo real, recomenda-se enviar apenas os campos estritamente necessários à intenção da pergunta.
3. **Limites de detecção determinística contra prompt injection e PII:** regras baseadas em padrões protegem contra os vetores conhecidos (`INC-05` e `INC-06`), mas não cobrem ataques puramente semânticos sem coleta de credenciais/PII nem categorias adicionais de dados pessoais (ex.: RG, endereço) não configuradas no `otel/collector-config.yaml`.
4. **Calibração do limiar semântico (`0,92`) e granularidade intra-tenant:** não há calibração estatística formal do threshold de similaridade nem segregação por cargo/departamento dentro da mesma empresa (RBAC intra-tenant no RAG e no cache).
5. **Confiabilidade da conta de RH e ausência de revisão humana:** caso uma credencial de RH seja comprometida e publique texto factualmente incorreto sem sinais de ataque, o conteúdo será aceito e indexado automaticamente, pois aprovação manual de documentos está fora de escopo.
6. **Proteção contínua contra regressões:** os controles implementados são verificados de forma determinística e pareada a cada alteração pelo gate de qualidade (`evals/gate.py` e `.github/workflows/quality-gate.yml`, conforme [ADR 0006](adr/0006-gate-qualidade-comparacao-pareada-ci.md)), reduzindo o risco de reintrodução silenciosa das falhas mitigadas.
