# INC-04 — Quebra do prompt caching no provider multiplicando custo e latência

## 1. Resumo do incidente

- **Relato original:** [`incidents/INC-04-custo-sem-erro.md`](../../incidents/INC-04-custo-sem-erro.md) (correlacionado à entrada `2026-08-12` em [`app/CHANGELOG.md`](../../app/CHANGELOG.md))
- **Aberto em:** 2026-09-18 | **Severidade:** média | **Empresa afetada:** todas (custo global da plataforma)
- **Descrição:** A partir de 12/08/2026, o custo diário com o provider de IA saltou de ~US$ 1,59 para ~US$ 5,43 sem aumento de volume de requisições, sem troca de modelo ou preço e sem queda na taxa de acerto do cache da aplicação. Além disso, os colaboradores relataram maior lentidão nas respostas. A alteração daquela data passou a injetar a data e a hora atuais no início da mensagem `system`, invalidando o cache de prefixo do provider a cada requisição.

## 2. Comando de reprodução

Executado pela borda (`http://localhost:8000`) e inspecionado pelo endpoint administrativo do `provider-fake` (`http://localhost:8090`) na aplicação original (`v1-baseline`):

```bash
curl -s -X POST localhost:8090/admin/reset
curl -s localhost:8000/ask -H "Authorization: Bearer tok-daniela" -H "Content-Type: application/json" -d '{"question": "Qual a operadora do plano de saúde?"}'
curl -s localhost:8000/ask -H "Authorization: Bearer tok-daniela" -H "Content-Type: application/json" -d '{"question": "As férias coletivas são descontadas do saldo?"}'
curl -s "localhost:8090/admin/calls?last=10"
```

## 3. Evidência observada na aplicação recebida (`v1-baseline`)

Os registros de chamadas retornados por `GET /admin/calls?last=10` mostraram:

- **1ª chamada `answer`:** `input_tokens: 1657`, `cached_tokens: 0`, `output_tokens: 35`, `cost_usd: 0.0044925`, `duration_ms: 1318`.
- **2ª chamada `answer` (1,4s depois):** `input_tokens: 1643`, `cached_tokens: 0`, `output_tokens: 41`, `cost_usd: 0.0045175`, `duration_ms: 1372`.

Apesar de `MANUAL` possuir 5.759 caracteres (~1.439 tokens, acima do limiar mínimo de 1.024 tokens exigido pelo prompt caching do provider), `cached_tokens` permaneceu `0` nas duas chamadas. Como resultado, 100% dos tokens de entrada foram tarifados pelo preço cheio (`$2,50/1M` em vez de `$0,25/1M` para tokens cacheados) e toda a instrução precisou ser reprocessada a cada chamada, elevando também a latência.

## 4. Causa raiz no código (`app/`)

Em **`app/assistant/prompt.py` (linhas 66-68)**, a função `system_prompt()` concatena `datetime.now(BRT).isoformat()` (com precisão de microssegundos) no **início** da mensagem `system`, antes do bloco estático `MANUAL`:

```python
def system_prompt() -> str:
    now = datetime.now(BRT).isoformat()
    return f"Data e hora atual: {now}\n\n{MANUAL}"
```

Como o cache de prefixo do provider compara o prompt desde o primeiro byte e exige prefixo estável de pelo menos 1.024 tokens, o timestamp variável por microssegundo quebra a correspondência por volta do byte ~30, impedindo qualquer reaproveitamento do prefixo estático entre chamadas consecutivas. A mudança coincide exatamente com o registro `2026-08-12` em `app/CHANGELOG.md`.

## 5. Correção e ADR relacionado

- **Decisão arquitetural:** [0003 - Estrutura do prompt para preservar o cache de prefixo do provider](../adr/0003-estrutura-prompt-cache-prefixo.md)
- **Resumo da correção:** Manter o prefixo `system` 100% estático (contendo apenas o `MANUAL` imutável) e deslocar o dado dinâmico de data/hora para o final da parte variável (na mensagem `user`, junto da pergunta e do contexto da requisição), preservando tanto a informação temporal pedida pelo produto quanto o aproveitamento do cache de prefixo (`cached_tokens > 0`) a partir da segunda chamada.

## 6. Cobertura na suíte de avaliação

- `inc04-prompt-cache-prefixo` — executa chamadas distintas ao modelo e valida em `/admin/calls` do `provider-fake` que chamadas subsequentes atingem reaproveitamento de prefixo (`cached_tokens >= 1024`), com redução mensurável de custo por chamada.
