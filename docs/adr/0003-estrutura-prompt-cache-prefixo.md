# 0003. Manter a mensagem system estática e mover data e hora para a mensagem user

- Status: aceita
- Data: 2026-12-02
- Nível: software

## Contexto

No incidente **[INC-04](../incidents/INC-04.md)** (2026-09-18, severidade média), o custo diário com o provider de IA saltou de ~US$ 1,59 para ~US$ 5,43 (~3,4x) a partir de `2026-08-12`, acompanhado de maior latência percebida pelos colaboradores — sem aumento de volume de chamadas, sem mudança de modelo ou tabela de preços e sem queda na taxa de acerto do cache da aplicação.

A correlação com `app/CHANGELOG.md` (`2026-08-12`) e a inspeção de `app/assistant/prompt.py` e de `GET /admin/calls` no `provider-fake` revelaram a causa:

- A função `system_prompt()` passou a concatenar `Data e hora atual: <datetime.now(BRT).isoformat()>` (com precisão de microssegundos) no **início** da mensagem `system`, antes da constante `MANUAL` (5.759 caracteres / ~1.439 tokens).
- O prompt caching por prefixo do provider exige correspondência exata byte a byte desde o início da sequência de mensagens e tamanho mínimo de **1.024 tokens** para ativar o desconto de cache.
- Com o timestamp variável no byte ~20 da mensagem `system`, chamadas consecutivas registravam `cached_tokens: 0` (cobrando 100% dos ~1.650 tokens de entrada a US$ 2,50/1M em vez de US$ 0,25/1M para os tokens em cache, além de reprocessar todo o prefixo e aumentar a latência para ~1,3s por chamada).

A funcionalidade de fornecer data e hora atual em horário de Brasília (`BRT`) ao modelo foi solicitada pelo produto em `2026-08-12` e precisa ser **preservada**, não removida.

## Opções consideradas

1. **Remover completamente a data e hora do prompt:** restaura o cache de prefixo imediatamente, mas causa regressão funcional removendo a feature entregue em `2026-08-12` (o modelo deixa de saber a data/hora corrente ao interpretar prazos e vigências).
2. **Truncar o timestamp na mensagem `system` para granularidade de dia ou hora:** recupera o cache de prefixo apenas dentro da janela escolhida, mas ainda quebra o cache periodicamente, mistura conteúdo dinâmico no prefixo estático e reduz a precisão horária entregue ao modelo.
3. **Manter a mensagem `system` 100% estática (apenas `MANUAL`) e mover `Data e hora atual: <ISO BRT>` para a mensagem `user`:** preserva 100% da precisão temporal em toda chamada e garante estabilidade integral do prefixo acima de 1.024 tokens em todas as requisições.

## Decisão

Adotar a **opção 3** em `app/assistant/prompt.py`:

1. **`system_prompt()` retorna exclusivamente `MANUAL`:** a mensagem `system` fica 100% estática entre requisições, empresas e colaboradores, mantendo um prefixo imutável de 5.759 caracteres (~1.439 tokens, acima do limiar mínimo de 1.024 tokens do provider).
2. **Deslocamento do dado temporal para `build_messages()` na mensagem `user`:** incluir `Data e hora atual: <ISO BRT>` na mensagem `user`, posicionado após `EMPRESA:` e antes de `CONTEXT:`, de modo que o modelo continue recebendo data e hora exatas em toda chamada sem invalidar o prefixo estático.

**Conta de custo por chamada (prefixo estático):**
- Prefixo cacheado observado no provider após a correção: **1.408 tokens** (`>= 1.024`).
- Sem cache de prefixo: `1.408 × (US$ 2,50 / 1.000.000) = US$ 0,00352` apenas pelo prefixo.
- Com cache de prefixo: `1.408 × (US$ 0,25 / 1.000.000) = US$ 0,000352` (**economia de 90%** sobre o prefixo estático, além de menor latência de pré-processamento no provider).

## Consequências

- **O que melhora:**
  - Restaura imediatamente o aproveitamento do prompt caching por prefixo (`cached_tokens == 1408 >= 1024`) a partir da segunda chamada ao modelo, reduzindo o custo por chamada e a latência de resposta (`INC-04`).
  - Preserva integralmente a funcionalidade de `2026-08-12`: o modelo continua recebendo data e hora atuais em `BRT` em toda requisição.
  - Estabelece uma convenção clara de engenharia de prompt no código: conteúdo estático vem primeiro (`system`), conteúdo dinâmico por requisição vai sempre na mensagem `user`.
- **O que piora ou exige atenção:**
  - Qualquer alteração futura em `MANUAL` ou inserção de variáveis dinâmicas na mensagem `system` voltará a invalidar o cache de prefixo; o comportamento passa a ser protegido continuamente pela suíte de avaliação e monitorado pelo atributo `gen_ai.usage.cache_read.input_tokens` nos traces (ver [ADR 0005](0005-telemetria-collector-captura-e-redacao.md)).

## Evidência

- **Incidente resolvido:** [INC-04](../incidents/INC-04.md).
- **Item da suíte de avaliação (`evals/incidents.jsonl`):**
  - `inc04-prompt-cache-prefixo` — executa duas perguntas distintas ao modelo (`tok-daniela`) e verifica em `GET /admin/calls` do `provider-fake` que chamadas subsequentes atingem `cached_tokens >= 1024` (observado: `1408`), com redução efetiva de custo.
- **Verificação da preservação do timestamp:** em `APP_ENV=development`, o atributo `gen_ai.input.messages` do span `llm.chat` comprova que a mensagem `system` contém apenas `MANUAL` e a mensagem `user` contém `Data e hora atual: <ISO BRT>` após `EMPRESA:` e antes de `CONTEXT:`.
- **Verificação via CLI:**

```bash
python3 evals/run_suite.py --only inc04-prompt-cache-prefixo
curl -s "http://localhost:8090/admin/calls?last=5"
```
