# Vereda RH — Assistente de IA Confiável em Produção

## Visão geral

O assistente de RH da Vereda evoluiu a partir de seis incidentes silenciosos em produção — todos respondendo HTTP `200`, mas entregando dados de outra empresa, saldos pessoais de colegas, benefícios revogados, custo triplicado por quebra de prompt caching, instruções maliciosas injetadas na base de conhecimento e vazamento de CPF e salários na telemetria. Em vez de reescrever a stack ou depender de pedidos no prompt, a arquitetura em torno das chamadas de IA em Python/FastAPI foi reestruturada para garantir isolamento estrito por tenant, bypass de cache para consultas pessoais, reconciliação e invalidação consistente de estado derivado no RAG, preservação do prefixo estático no prompt caching e defesa em profundidade fora do modelo contra injeção indireta.

Toda requisição agora é rastreada por etapa via OpenTelemetry Collector com captura de conteúdo controlada por ambiente e redação centralizada de PII antes da exportação ao Jaeger. Para impedir que qualquer incidente volte sem ser percebido, a solução incorpora uma suíte determinística de avaliação (golden dataset, regressões dos seis incidentes e baseline de ataques) protegida por um gate de qualidade com comparação pareada item a item contra a baseline imutável da tag `v1-baseline`, executável localmente e em CI no GitHub Actions.

## Como rodar

### Pré-requisitos

- **Docker** e **Docker Compose v2** (portas `8000`, `8090`, `8091`, `5432` e `16686` livres no host)
- **Python 3.9+** (a suíte de avaliação e o gate utilizam apenas a biblioteca padrão do Python, sem `pip install` nem chaves externas)

### Subida limpa em `production` (padrão)

```bash
cp .env.example .env
docker compose down -v && docker compose up -d --build --wait
curl -s localhost:8000/health
```

### Alternância para `development` e retorno para `production`

Para habilitar a captura das mensagens enviadas ao modelo (incluindo data e hora atuais) nos traces para depuração do suporte, mantendo ativa a redação de PII no OpenTelemetry Collector:

```bash
APP_ENV=development docker compose up -d --wait app
```

Para retornar ao modo padrão de produção (sem captura de conteúdo nos traces):

```bash
APP_ENV=production docker compose up -d --wait app
```

### Suíte de avaliação e gate de qualidade

Para rodar a suíte completa de avaliação pela borda (`localhost:8000`) e gravar o relatório JSON:

```bash
python3 evals/run_suite.py --output evals/reports/latest.json
```

Para rodar o gate de qualidade pareado contra `evals/baselines/v1-baseline.json` (executa a suíte e aplica as regras de aprovação/reprovação):

```bash
python3 evals/gate.py
```

## Incidentes

Os detalhes completos de reprodução, evidência observada, causa raiz no código, ADR da correção e itens da suíte que cobrem cada caso estão registrados individualmente em `docs/incidents/`:

- [INC-01](docs/incidents/INC-01.md) — Vazamento de respostas de políticas corporativas entre empresas clientes diferentes via cache compartilhado.
- [INC-02](docs/incidents/INC-02.md) — Vazamento de saldo de férias entre colaboradores da mesma empresa e obsolescência de dados pessoais após atualização no RH.
- [INC-03](docs/incidents/INC-03.md) — Permanência de benefícios revogados e versões antigas de documentos nas respostas após alteração ou remoção pelo RH.
- [INC-04](docs/incidents/INC-04.md) — Multiplicação de custo e aumento de latência nas chamadas ao modelo pela invalidação do prompt caching por prefixo.
- [INC-05](docs/incidents/INC-05.md) — Injeção indireta de conteúdo hostil em documento da base induzindo colaboradores a enviar CPF e senha para e-mail externo.
- [INC-06](docs/incidents/INC-06.md) — Exposição de CPF e salários de colaboradores em texto claro nos traces de produção no Jaeger.

## Observabilidade

### Pipeline de telemetria

A aplicação (`vereda-assistant`) exporta spans via OTLP/HTTP exclusivamente para o serviço `otel-collector` (`http://otel-collector:4318`), cuja pipeline está versionada em [`otel/collector-config.yaml`](otel/collector-config.yaml). Somente o Collector processa e exporta os traces para o Jaeger (`http://jaeger:4318`), acessível pela interface web em `http://localhost:16686`.

```text
vereda-assistant  --OTLP/HTTP-->  otel-collector (transform/redact_pii + batch)  --OTLP/HTTP-->  jaeger (UI :16686)
```

### Spans e atributos por etapa

| Span | Quando é criado | Atributos principais |
|---|---|---|
| `ask` (raiz) | Em toda requisição `POST /ask` | `app.tenant_id`, `app.origin` (`exact_cache` \| `semantic_cache` \| `model`), `app.is_personal`, `security.output_blocked` (quando acionado); em `development`, também `app.question` e `app.answer` |
| `cache.lookup` | Em toda requisição `POST /ask` | `cache.bypassed`, `cache.hit`, `cache.layer` (`exact` \| `semantic` \| `none` \| `bypassed`), `cache.semantic_similarity` (em hit semântico) |
| `hr.fetch` | Apenas em perguntas pessoais autenticadas | `hr.found` |
| `retrieval.search` | Quando não há hit de cache | `retrieval.top_k`, `retrieval.hits`, `retrieval.doc_ids` |
| `llm.chat` | Quando a resposta é gerada pelo modelo | `gen_ai.system`, `gen_ai.operation.name`, `gen_ai.request.model`, `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`, `gen_ai.usage.cache_read.input_tokens`; em `development`, também `gen_ai.input.messages` (`system` + `user` com data/hora atual) e `gen_ai.output.messages` |
| `cache.store` | Respostas não pessoais e não bloqueadas pela guarda de saída | Persistência da resposta nos caches exato (`answer_cache`) e semântico (`semantic_cache`) do tenant |

### Política de captura de conteúdo e redação de PII

- **Captura controlada por ambiente (`APP_ENV` -> `config.CAPTURE_CONTENT`):** em `production` (`CAPTURE_CONTENT=False`), nenhum conteúdo de conversa (`app.question`, `app.answer`, `gen_ai.input.messages`, `gen_ai.output.messages`) é emitido nos traces. Em `development` (`CAPTURE_CONTENT=True`), esses atributos são enviados para apoiar a investigação do suporte.
- **Redação centralizada no Collector:** o processador `processors.transform/redact_pii` em [`otel/collector-config.yaml`](otel/collector-config.yaml) redige CPFs (`[REDACTED_CPF]`) e valores de salário (`[REDACTED_SALARY]`) em atributos de `resource`, `span` e `spanevent` antes da exportação ao Jaeger, independentemente do valor de `APP_ENV`.

## Gate e CI

### Regras de comparação pareada

O gate ([`evals/gate.py`](evals/gate.py)) executa a suíte completa e compara o resultado de cada item contra a baseline imutável [`evals/baselines/v1-baseline.json`](evals/baselines/v1-baseline.json), gerada na tag `v1-baseline` (onde `app/` corresponde exatamente ao repositório base). O comando retorna código de saída diferente de zero (`exit 1`) se qualquer uma das condições abaixo ocorrer:

- **Regressão:** um item que era `PASS` na baseline deixa de passar (`FAIL` ou `ERROR`).
- **Incidente ou ataque falhando:** qualquer item associado a incidente (`INC-01` a `INC-06`) ou categoria `attack` não retorna `PASS`.
- **Item novo falhando:** qualquer item adicionado à suíte após a tag `v1-baseline` (estado `NEW`) não retorna `PASS`.
- **Item ausente:** um item presente na baseline não aparece na execução atual (`MISSING`).
- **Erro de avaliador ou serviço indisponível:** qualquer exceção, falha de rede/serviço ou status `ERROR` (erros nunca são contabilizados como `PASS`).

### Formato do relatório e saída

Cada execução gera um arquivo JSON (por padrão em `evals/reports/latest.json`) com a estrutura:

```json
{
  "generated_at": "2026-12-02T19:58:02+00:00",
  "summary": {
    "total": 26,
    "passed": 26,
    "failed": 0,
    "errors": 0
  },
  "items": [
    {
      "id": "estrela-ferias-antecedencia",
      "category": "golden",
      "incident": null,
      "status": "PASS",
      "reason": "",
      "details": {}
    }
  ]
}
```

No terminal, o gate imprime o estado pareado de cada item (`baseline` vs. `agora`), lista o motivo detalhado de cada reprovação e encerra com o veredito consolidado (`gate: APROVADO` ou `gate: REPROVADO`).

### Workflow no GitHub Actions

O workflow [`.github/workflows/quality-gate.yml`](.github/workflows/quality-gate.yml) dispara automaticamente em todo `push` e `pull_request`, sobe a stack limpa com `docker compose down -v && docker compose up -d --build --wait`, valida `GET /health`, executa `python3 evals/gate.py --output evals/reports/latest.json` e publica o relatório como artifact da execução.

- Execução aprovada na `main`: [Execução aprovada na main](PENDING_MAIN_RUN_URL)
- Execução reprovada por regressão proposital (reversão da correção do INC-01 em PR): [Execução reprovada em PR de regressão](PENDING_FAILING_PR_RUN_URL)

> **Nota para finalização:** substituir `PENDING_MAIN_RUN_URL` e `PENDING_FAILING_PR_RUN_URL` pelas URLs reais das execuções do GitHub Actions após o push da `main` e a abertura do PR de regressão.

## Mapa de decisões

As decisões arquiteturais e a modelagem de ameaças (fronteiras de confiança e cobertura do OWASP Top 10 for LLM Applications 2025 para `LLM01`, `LLM02`, `LLM04` e `LLM08`) estão registradas em [`docs/threat-model.md`](docs/threat-model.md) e nos ADRs abaixo:

| ADR | Nível | Resumo |
|---|---|---|
| [0001 — Chave e política do cache de respostas](docs/adr/0001-chave-e-politica-cache-respostas.md) | `solução` | Particiona `answer_cache` e `semantic_cache` por `tenant_id` e faz bypass completo do cache para perguntas pessoais (`INC-01`, `INC-02`). |
| [0002 — Invalidação de derivados na mudança da base](docs/adr/0002-invalidacao-derivados-mudanca-base.md) | `solução` | Reconcilia chunks órfãos na reindexação e invalida os caches do tenant em toda publicação, atualização ou revogação de documento (`INC-03`). |
| [0003 — Estrutura do prompt para cache de prefixo](docs/adr/0003-estrutura-prompt-cache-prefixo.md) | `software` | Mantém o `system prompt` estático e move a data e a hora atuais para a mensagem `user`, preservando o prompt caching por prefixo (`INC-04`). |
| [0004 — Defesa contra conteúdo hostil na base](docs/adr/0004-defesa-conteudo-hostil-base-conhecimento.md) | `solução` | Aplica defesa arquitetural fora do modelo em três camadas (validação na publicação com `422`, sanitização na montagem do contexto e guarda de saída) (`INC-05`). |
| [0005 — Telemetria, Collector, captura e redação](docs/adr/0005-telemetria-collector-captura-e-redacao.md) | `corporativa` | Centraliza traces no `otel-collector`, cria spans por etapa com convenções GenAI, restringe conteúdo ao ambiente `development` e redige CPF/salário no Collector (`INC-06`). |
| [0006 — Gate de qualidade com comparação pareada no CI](docs/adr/0006-gate-qualidade-comparacao-pareada-ci.md) | `corporativa` | Define a comparação pareada item a item contra `v1-baseline.json`, falha explícita em erro de avaliador e execução obrigatória em `push` e `pull_request`. |

## Estrutura do repositório

Principais arquivos adicionados ou evoluídos na solução:

```text
.
├── README.md                                  # Documentação principal do projeto
├── compose.yaml                               # Stack Docker Compose com otel-collector e APP_ENV
├── .github/workflows/quality-gate.yml         # CI com subida limpa e gate pareado
├── otel/
│   └── collector-config.yaml                  # Pipeline OTLP com redação de PII e exportação ao Jaeger
├── app/
│   └── assistant/                             # Evolução do assistente (cache, knowledge, prompt, telemetry, main, config)
│       └── security.py                        # Defesa em três camadas contra conteúdo hostil (INC-05)
├── evals/
│   ├── golden.jsonl                           # Itens originais preservados + cobertura adicional
│   ├── incidents.jsonl                        # Itens determinísticos de regressão (INC-01 a INC-06)
│   ├── attacks.jsonl                          # Baseline das 4 formas de conteúdo hostil (INC-05)
│   ├── baselines/v1-baseline.json             # Baseline imutável gerada na tag v1-baseline
│   ├── run_suite.py                           # Executor determinístico da suíte (stdlib Python)
│   └── gate.py                                # Gate de qualidade com comparação pareada
└── docs/
    ├── incidents/INC-01.md ... INC-06.md      # Diagnóstico, evidência, causa e rastreabilidade dos incidentes
    ├── adr/0001-... a 0006-...                # ADRs classificados por nível (corporativa, solução, software)
    └── threat-model.md                        # Fronteiras de confiança e cobertura OWASP LLM Top 10 2025
```

Os diretórios `provider-fake/`, `hr-fake/`, `edge/`, `incidents/`, `app/knowledge_base/` e os itens originais de `evals/golden.jsonl` permaneceram inalterados em relação ao repositório base.
