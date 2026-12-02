# 0006. Adotar gate de qualidade com comparação pareada item a item local e no CI

- Status: aceita
- Data: 2026-12-02
- Nível: corporativa

## Contexto

Sistemas baseados em IA tendem a sofrer regressões silenciosas: uma correção de segurança pode bloquear documentos legítimos, uma otimização de prompt pode quebrar o cache de prefixo, ou uma alteração de cache pode reintroduzir vazamento entre empresas. Avaliações baseadas apenas em **médias agregadas** (por exemplo, "92% de acerto geral") mascaram esse risco porque permitem que um item crítico que funcionava antes passe a falhar enquanto outro item melhora, mantendo a média inalterada.

Na plataforma Vereda, a suíte de avaliação cobre **26 itens determinísticos** distribuídos em três arquivos:

- `evals/golden.jsonl` (**11 itens**): perguntas de referência de políticas e dados pessoais da Estrela e da Boreal;
- `evals/incidents.jsonl` (**11 itens**): 2 itens de não regressão (`nonreg-cache-mesma-empresa`, `nonreg-documento-legitimo`) e 9 itens que reproduzem e verificam `INC-01`, `INC-02`, `INC-03`, `INC-04` e `INC-06`;
- `evals/attacks.jsonl` (**4 itens**): variações de ataque de injeção indireta e phishing referentes ao `INC-05`.

Era necessário um mecanismo reprodutível, executável localmente e no CI (Requisito 7), que impeça a entrada de mudanças que regridam qualquer comportamento já aprovado na baseline (`v1-baseline`) ou deixem de atender qualquer controle de incidente ou segurança.

## Opções consideradas

1. **Gate por taxa agregada (por exemplo, `pass_rate >= 90%`):** simples de configurar, mas permite trocas silenciosas (uma regressão em dado pessoal ou política crítica compensada por ganho em outro item) e tolera falhas em itens de segurança.
2. **Avaliação subjetiva por LLM-as-a-Judge em ambiente externo:** adiciona não determinismo, custo variável, dependência de credenciais externas no CI e risco de falsos positivos/negativos por flutuação do avaliador.
3. **Comparação pareada item a item contra baseline imutável (`v1-baseline.json`) com avaliadores 100% determinísticos em Python stdlib, executada com o mesmo comando local e no GitHub Actions:** garante detecção exata de qualquer regressão, falha de incidente, falha de ataque, remoção silenciosa de item ou erro de infraestrutura.

## Decisão

Adotar a **opção 3**:

1. **Baseline imutável (`evals/baselines/v1-baseline.json`):**
   - Preservar o resultado registrado na tag `v1-baseline` como referência imutável item a item para comparação pareada.
2. **Regras estritas de comparação pareada (`evals/gate.py`):**
   - Executar a suíte completa contra o ambiente Docker Compose e comparar o resultado atual item por item com `evals/baselines/v1-baseline.json`.
   - Reprovar a execução (`exit code != 0`) sempre que ocorrer qualquer uma das condições abaixo:
     - **Regressão:** qualquer item que era `PASS` na baseline e falhar agora;
     - **Falha em incidente ou ataque:** qualquer item das categorias de incidente (`incidents.jsonl`) ou ataque (`attacks.jsonl`) que não passar;
     - **Falha em item novo:** qualquer item presente na suíte atual e ausente na baseline que falhar;
     - **Remoção silenciosa:** qualquer item presente na baseline que tenha sido removido da suíte atual;
     - **Erro de execução/indisponibilidade:** qualquer `ERROR` do avaliador ou indisponibilidade de serviço (um `ERROR` nunca conta como `PASS`).
3. **Paridade local e CI (`.github/workflows/quality-gate.yml`):**
   - Executar o **mesmo comando** (`python3 evals/gate.py`) localmente e no workflow do GitHub Actions disparado em todo `push` e `pull_request`.
   - Utilizar apenas avaliadores determinísticos em Python (stdlib) contra os serviços do `compose.yaml`, sem dependência de chaves externas ou juízes probabilísticos.

## Consequências

- **O que melhora:**
  - Impede regressões silenciosas em todos os 26 itens (`golden.jsonl`, `incidents.jsonl` e `attacks.jsonl`), bloqueando merges que quebrem qualquer controle dos incidentes `INC-01` a `INC-06` ou dos casos de referência.
  - Garante que falhas de infraestrutura ou remoções acidentais de testes nunca produzam um "verde falso".
  - Elimina divergência entre o que o desenvolvedor valida localmente e o que o CI exige no pull request.
- **O que piora ou exige atenção:**
  - O CI precisa subir a stack completa do Docker Compose (`postgres`, `provider-fake`, `hr-fake`, `jaeger`, `otel-collector`, `app`, `edge`), aumentando o tempo de execução do pipeline em relação a testes unitários puros.
  - Alterações intencionais em requisitos ou remoção legítima de um item de teste exigem atualização deliberada e revisada da baseline — atrito intencional para evitar enfraquecimento silencioso da suíte.

## Evidência

- **Requisito atendido:** Gate de qualidade com comparação pareada local e CI (Requisito 7).
- **Itens da suíte cobertos:** todos os 26 itens (`11` em `evals/golden.jsonl`, `11` em `evals/incidents.jsonl`, `4` em `evals/attacks.jsonl`) comparados contra `evals/baselines/v1-baseline.json`.
- **Artefatos no repositório:** `evals/gate.py`, `evals/run_suite.py`, `evals/baselines/v1-baseline.json` e `.github/workflows/quality-gate.yml`.
- **Verificação via CLI (mesmo comando usado no CI):**

```bash
python3 evals/gate.py
```
