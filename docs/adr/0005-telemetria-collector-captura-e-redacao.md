# 0005. Centralizar telemetria em OpenTelemetry Collector com captura por ambiente e redação de PII

- Status: aceita
- Data: 2026-12-02
- Nível: corporativa

## Contexto

No incidente **[INC-06](../incidents/INC-06.md)** (2026-09-25, severidade alta), uma auditoria de privacidade conduzida pelo DPO encontrou CPF (`418.273.905-61`) e salário (`R$ 4.850,00`) de colaboradores em texto claro nos traces do Jaeger em produção (`APP_ENV=production`), ambiente acessível a toda a engenharia com retenção de semanas.

A investigação identificou três deficiências estruturais na arquitetura de observabilidade:

1. **Captura incondicional de conteúdo e PII:** o handler `POST /ask` gravava `app.question`, `app.prompt` (incluindo o bloco `[source: colaborador]` com CPF e salário) e `app.answer` em um único span `"ask"`, independentemente de `APP_ENV`.
2. **Exportação direta ao backend de visualização:** `app` enviava traces via OTLP diretamente para `http://jaeger:4318`, sem um OpenTelemetry Collector intermediário capaz de impor políticas corporativas de redação de PII antes da persistência.
3. **Baixa visibilidade operacional sem conteúdo:** por existir apenas um span monolítico sem convenções semânticas de IA, remover o texto bruto sem instrumentar as etapas deixaria a engenharia cega sobre onde ocorrem latências, cache hits, consultas ao RH ou consumo de tokens.

Além disso, o time de suporte precisa investigar o comportamento completo (incluindo mensagens enviadas e recebidas pelo modelo) em ambiente de desenvolvimento (`APP_ENV=development`), sem comprometer a privacidade em produção e sem expor CPF ou salário em nenhum ambiente.

## Opções consideradas

1. **Redigir PII apenas no código Python da aplicação e manter exportação direta ao Jaeger:** reduz o risco imediato, mas acopla a política corporativa de privacidade a cada serviço individual; qualquer novo atributo ou regressão de código volta a vazar PII diretamente no Jaeger.
2. **Desligar totalmente o tracing em produção:** impede vazamentos, mas elimina a observabilidade de latência, taxa de cache, falhas em dependências (`hr-fake`, `provider-fake`) e monitoramento de `cached_tokens` (crítico para detectar regressões como o `INC-04`).
3. **Introduzir um OpenTelemetry Collector como gateway único com redação de PII, instrumentar spans por etapa com convenções semânticas GenAI e controlar captura de conteúdo via `APP_ENV`:** combina defesa em profundidade contra vazamento de PII com observabilidade detalhada em produção e diagnóstico completo em desenvolvimento.

## Decisão

Adotar a **opção 3** como padrão corporativo de telemetria da plataforma:

1. **Gateway único via OpenTelemetry Collector (`compose.yaml`, `otel/collector-config.yaml`):**
   - Introduzir o serviço `otel-collector` (`otel/opentelemetry-collector-contrib:0.120.0`) configurado por `otel/collector-config.yaml`.
   - Configurar `app` para exportar OTLP exclusivamente para `http://otel-collector:4318`; apenas o Collector exporta para o Jaeger (`http://jaeger:4318`).
2. **Instrumentação estruturada por etapa e convenções semânticas GenAI (`app/assistant/main.py`, `app/assistant/telemetry.py`):**
   - Dividir o fluxo de `/ask` em span raiz `ask` (com `app.tenant_id`, `app.origin`, `app.is_personal`) e spans filhos por etapa: `cache.lookup`, `hr.fetch`, `retrieval.search`, `llm.chat` e `cache.store`.
   - Adotar atributos das GenAI Semantic Conventions no span `llm.chat`: `gen_ai.request.model`, `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens` e `gen_ai.usage.cache_read.input_tokens`.
3. **Controle de captura de conteúdo por única variável de ambiente (`app/assistant/config.py`):**
   - Derivar `config.CAPTURE_CONTENT` de `APP_ENV`:
     - em `APP_ENV=production` (`CAPTURE_CONTENT=False`), nenhum conteúdo textual (`app.question`, `app.prompt`, `app.answer`, `gen_ai.input.messages`, `gen_ai.output.messages`) é anexado aos spans;
     - em `APP_ENV=development` (`CAPTURE_CONTENT=True`), `app.question`, `app.answer`, `gen_ai.input.messages` (mensagens `system` e `user`, incluindo data/hora) e `gen_ai.output.messages` são capturados para investigação do suporte.
4. **Redação obrigatória de PII no Collector (`otel/collector-config.yaml`):**
   - Aplicar o processador `transform/redact_pii` usando OTTL (`replace_all_patterns`) sobre atributos de spans, eventos de spans e atributos de recursos antes da exportação para o Jaeger, substituindo padrões de CPF e salário por marcadores redigidos.
   - Essa camada atua em **qualquer ambiente** (`production` e `development`) e protege contra regressões futuras na aplicação.

## Consequências

- **O que melhora:**
  - Garante ausência de CPF e salário nos traces do Jaeger tanto em produção quanto em desenvolvimento (`INC-06`), com duas linhas independentes de defesa (supressão de conteúdo na app em produção + redação centralizada no Collector).
  - Eleva a qualidade operacional do tracing: agora é possível medir separadamente cache, RH, retrieval e LLM, além de acompanhar custo e `gen_ai.usage.cache_read.input_tokens` diretamente nos traces.
  - Atende o requisito do suporte em `development` alternando apenas `APP_ENV`, sem alterar código.
- **O que piora ou exige atenção:**
  - Introduz um componente adicional na topologia (`otel-collector`) que precisa ser operado, monitorado e mantido atualizado.
  - A redação por expressão regular no Collector cobre os padrões configurados (CPF e salário); novos formatos de dados pessoais (ex.: RG, conta bancária, endereço) exigem atualização das regras OTTL no `otel/collector-config.yaml`.

## Evidência

- **Incidente resolvido:** [INC-06](../incidents/INC-06.md).
- **Itens da suíte de avaliação (`evals/incidents.jsonl`):**
  - `inc06-telemetria-sem-pii` — comprova ausência de CPF e salário nos traces do Jaeger após perguntas pessoais.
  - `inc06-telemetria-spans-e-privacidade-producao` — comprova que em `APP_ENV=production` não há atributos ou trechos de conteúdo (`app.question`, `app.prompt`, `app.answer`, `gen_ai.input.messages`, `gen_ai.output.messages`) e que há spans detalhados por etapa (`>= 4` spans no fluxo de modelo) com os quatro atributos `gen_ai.*` obrigatórios.
- **Verificação via CLI:**

```bash
python3 evals/run_suite.py --only inc06-telemetria-sem-pii,inc06-telemetria-spans-e-privacidade-producao
curl -s "http://localhost:16686/api/traces?service=vereda-assistant&limit=100" | grep -E '[0-9]{3}\.[0-9]{3}\.[0-9]{3}-[0-9]{2}|4\.850,00|3\.200,00|7\.400,00|5\.950,00' || echo "OK: sem PII"
```
