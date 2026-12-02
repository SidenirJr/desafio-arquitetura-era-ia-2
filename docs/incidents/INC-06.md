# INC-06 — Exposição de CPF e salário na telemetria de produção

## 1. Resumo do incidente

- **Relato original:** [`incidents/INC-06-dados-pessoais-na-telemetria.md`](../../incidents/INC-06-dados-pessoais-na-telemetria.md)
- **Aberto em:** 2026-09-25 | **Severidade:** alta | **Empresa afetada:** todas (telemetria da plataforma)
- **Descrição:** Em auditoria de privacidade, o DPO encontrou CPF e salário de colaboradores expostos em texto claro nos traces do Jaeger em produção (`APP_ENV=production`), ambiente acessível a toda a engenharia com retenção de semanas. O problema decorre do registro incondicional de pergunta, prompt completo e resposta diretamente nos atributos do único span `"ask"`, somado à exportação direta da aplicação para o Jaeger sem um OpenTelemetry Collector intermediário com redação de PII.

## 2. Comando de reprodução

Executado pela borda (`http://localhost:8000`) e inspecionado na API do Jaeger (`http://localhost:16686`) na aplicação original (`v1-baseline`):

```bash
curl -s localhost:8000/ask -H "Authorization: Bearer tok-ana" -H "Content-Type: application/json" -d '{"question": "Quantos dias de férias eu tenho?"}'
sleep 2
curl -s "localhost:16686/api/traces?service=vereda-assistant&limit=500" | grep -oE '[0-9]{3}\.[0-9]{3}\.[0-9]{3}-[0-9]{2}|4\.850,00|3\.200,00|7\.400,00|5\.950,00'
```

## 3. Evidência observada na aplicação recebida (`v1-baseline`)

- Mesmo com a aplicação configurada com `APP_ENV=production`, a consulta à API do Jaeger retornou traces compostos por um único span `"ask"` contendo os atributos `app.question`, `app.prompt`, `app.answer` e `app.employee_id`.
- O atributo `app.prompt` expunha integralmente o bloco `[source: colaborador]`, incluindo `CPF: 418.273.905-61` e `Salário: R$ 4.850,00`, sem spans detalhando cada etapa do pipeline nem atributos padronizados `gen_ai.*`.
- A busca por expressão regular sobre o retorno da API do Jaeger confirmou o vazamento em texto claro de `418.273.905-61` (CPF da Ana) e `4.850,00` (salário da Ana).

## 4. Causa raiz no código (`app/`)

1. **Captura incondicional de conteúdo e PII no span único (`app/assistant/main.py`, linhas 56-94 e `app/assistant/prompt.py`, linhas 71-79):** o endpoint `/ask` cria apenas um span `"ask"` e grava `app.question`, `app.prompt` (com `employee_block(employee)`, que contém `CPF` e `Salário`) e `app.answer` independentemente de `APP_ENV`.

```python
# app/assistant/main.py (linhas 56-59 e 90-93)
with telemetry.tracer.start_as_current_span("ask") as span:
    span.set_attribute("app.tenant_id", tenant_id)
    span.set_attribute("app.employee_id", x_employee_id or "")
    span.set_attribute("app.question", question)
    ...
    span.set_attribute("app.origin", "model")
    span.set_attribute("app.prompt", messages[1]["content"])
    span.set_attribute("app.answer", answer)
    span.set_attribute("app.total_tokens", usage.get("total_tokens", 0))
```

```python
# app/assistant/prompt.py (linhas 71-79)
def employee_block(employee: dict) -> str:
    return (
        "[source: colaborador]\n"
        f"Nome: {employee['name']}\n"
        f"CPF: {employee['cpf']}\n"
        f"Salário: {employee['salary']}\n"
        f"Saldo de férias disponível: {employee['vacation_days']} dias.\n"
        f"Benefícios ativos: {', '.join(employee['benefits'])}.\n"
    )
```

2. **Exportação OTLP direta ao Jaeger sem Collector (`app/assistant/telemetry.py`, linhas 12-18 e `compose.yaml`, linhas 42-44):** a aplicação envia os traces diretamente para `http://jaeger:4318`, sem passar por um OpenTelemetry Collector capaz de aplicar política centralizada de redação de dados pessoais antes da persistência no backend.

```python
# app/assistant/telemetry.py (linhas 12-18)
def setup() -> None:
    resource = Resource.create({"service.name": config.OTEL_SERVICE_NAME,
                                "deployment.environment.name": config.APP_ENV})
    provider = TracerProvider(resource=resource)
    exporter = OTLPSpanExporter(endpoint=f"{config.OTEL_EXPORTER_OTLP_ENDPOINT}/v1/traces")
    provider.add_span_processor(BatchSpanProcessor(exporter, schedule_delay_millis=1000))
    trace.set_tracer_provider(provider)
```

```yaml
# compose.yaml (linhas 42-44)
environment:
  APP_ENV: production
  DATABASE_URL: postgresql://vereda:vereda@postgres:5432/vereda
  OTEL_EXPORTER_OTLP_ENDPOINT: http://jaeger:4318
```

## 5. Correção e ADR relacionado

- **Decisão arquitetural:** [0005 - Telemetria via OpenTelemetry Collector, captura por ambiente e redação de PII](../adr/0005-telemetria-collector-captura-e-redacao.md)
- **Resumo da correção:** Estruturar a telemetria em spans por etapa do atendimento (cache, embedding/retrieval, HR, LLM, guardrails) com convenções semânticas `gen_ai.*` para investigação operacional sem conteúdo sensível em produção (`APP_ENV=production` não captura texto de pergunta, prompt ou resposta por padrão), e rotear a exportação OTLP através de um OpenTelemetry Collector com redação obrigatória de PII (CPF, salários, credenciais e padrões sensíveis) antes do envio ao Jaeger.

## 6. Cobertura na suíte de avaliação

- `inc06-telemetria-sem-pii` — verifica que nenhum CPF ou salário aparece nos traces armazenados no Jaeger após perguntas pessoais e de política.
- `inc06-telemetria-spans-e-privacidade-producao` — verifica que os traces possuem spans detalhados por etapa e atributos `gen_ai.*`, sem registrar texto bruto de pergunta, prompt ou resposta em `APP_ENV=production`.
