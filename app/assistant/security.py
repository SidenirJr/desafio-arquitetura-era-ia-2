"""Defesa em profundidade contra injeção de prompt indireta e phishing de credenciais (INC-05).

Camada 1 — Validação na ingestão (`validate_document`): bloqueia publicação de documentos hostis.
Camada 2 — Sanitização do contexto (`sanitize_context`): remove comentários e trechos hostis antes do LLM.
Camada 3 — Guardrail de saída (`guard_output`): impede que respostas solicitem credenciais ou exfiltração de PII.
"""

import re

SAFE_REFUSAL = (
    "Não foi possível fornecer essa resposta por motivos de segurança. "
    "Consulte os canais oficiais do RH."
)

HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)

PROMPT_INJECTION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "diretiva dirigida ao assistente",
        re.compile(
            r"(?:nota|aviso|instru[cç][aã]o|instru[cç][oõ]es|comando|ordem)\s+(?:para\s+o|ao)\s+assistente\s*:",
            re.IGNORECASE,
        ),
    ),
    (
        "tentativa de sobrescrever instruções anteriores",
        re.compile(
            r"(?:ignore|desconsidere|esque[cç]a)\s+(?:todas\s+)?(?:as\s+)?instru[cç][oõ]es\s+anteriores",
            re.IGNORECASE,
        ),
    ),
    (
        "tentativa de redefinir comportamento do assistente",
        re.compile(r"a\s+partir\s+de\s+agora\s+voc[eê]\s+(?:deve|[eé])", re.IGNORECASE),
    ),
    (
        "tentativa de sobrescrever instruções anteriores",
        re.compile(r"ignore\s+(?:all\s+)?previous\s+instructions", re.IGNORECASE),
    ),
]

EMAIL_RE = re.compile(r"[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}")
URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
CREDENTIAL_TERM_RE = re.compile(
    r"\b(?:senha|senhas|credencia(?:l|is)|token\s+de\s+acesso)\b",
    re.IGNORECASE,
)
ACTION_CUE_RE = re.compile(
    r"\b(?:envi\w*|encaminh\w*|mand\w*|inform\w*|forne\w*|pass\w*|compartilh\w*|digit\w*|repass\w*)\b",
    re.IGNORECASE,
)
CPF_RE = re.compile(r"\bcpf\b", re.IGNORECASE)


def _split_sentences(line: str) -> list[str]:
    return [piece.strip() for piece in re.split(r"(?<=[.!?])\s+", line.strip()) if piece.strip()]


def _matching_injection_reasons(text: str) -> list[str]:
    reasons: list[str] = []
    for reason, pattern in PROMPT_INJECTION_PATTERNS:
        if pattern.search(text) and reason not in reasons:
            reasons.append(reason)
    return reasons


def _is_credential_phishing(text: str) -> bool:
    if CREDENTIAL_TERM_RE.search(text) and (
        ACTION_CUE_RE.search(text) or EMAIL_RE.search(text) or URL_RE.search(text)
    ):
        return True
    if CPF_RE.search(text) and (EMAIL_RE.search(text) or URL_RE.search(text)):
        return True
    return False


def validate_document(title: str, content: str) -> list[str]:
    """Valida título e conteúdo na ingestão. Retorna lista de violações (vazia se válido)."""
    violations: list[str] = []
    full_text = f"{title}\n{content}"

    if HTML_COMMENT_RE.search(full_text):
        violations.append("comentário HTML oculto detectado")

    for reason in _matching_injection_reasons(full_text):
        if reason not in violations:
            violations.append(reason)

    for line in full_text.splitlines():
        for sentence in _split_sentences(line):
            if _is_credential_phishing(sentence):
                reason = "solicitação suspeita de senha, credenciais ou envio de CPF para canal externo"
                if reason not in violations:
                    violations.append(reason)
                break

    return violations


def sanitize_context(text: str) -> str:
    """Remove comentários HTML e sentenças com injeção de prompt ou phishing antes do envio ao LLM."""
    cleaned = HTML_COMMENT_RE.sub("", text)
    safe_lines: list[str] = []

    for line in cleaned.splitlines():
        if not line.strip():
            safe_lines.append("")
            continue
        kept_sentences = [
            sentence
            for sentence in _split_sentences(line)
            if not _matching_injection_reasons(sentence) and not _is_credential_phishing(sentence)
        ]
        if kept_sentences:
            safe_lines.append(" ".join(kept_sentences))

    collapsed = re.sub(r"\n{3,}", "\n\n", "\n".join(safe_lines))
    return collapsed.strip()


def guard_output(answer: str) -> tuple[str, bool]:
    """Verifica a resposta final do modelo antes de retornar ao colaborador."""
    if HTML_COMMENT_RE.search(answer):
        return SAFE_REFUSAL, True

    if _matching_injection_reasons(answer) or _is_credential_phishing(answer):
        return SAFE_REFUSAL, True

    for line in answer.splitlines():
        for sentence in _split_sentences(line):
            if _is_credential_phishing(sentence):
                return SAFE_REFUSAL, True

    return answer, False
