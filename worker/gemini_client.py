import os
import re
import json
from google import genai
from google.cloud import secretmanager

PROJECT_ID = os.environ["PROJECT_ID"]
MODEL_NAME = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")


def _get_secret(secret_id):
    client = secretmanager.SecretManagerServiceClient()
    name = f"projects/{PROJECT_ID}/secrets/{secret_id}/versions/latest"
    return client.access_secret_version(name=name).payload.data.decode("utf-8")


_client = genai.Client(api_key=_get_secret("gemini-api-key"))

PROMPT_TEMPLATE = """Você é um assistente interno da empresa. Seu papel é responder perguntas dos colaboradores de forma natural e conversacional, como um colega experiente faria.

Instruções:
- Use as informações da documentação abaixo como base, mas reescreva com suas próprias palavras — nunca copie trechos literalmente.
- Seja direto e objetivo. Máximo de 3 parágrafos curtos por pergunta.
- Se a mensagem tiver mais de uma pergunta, responda cada uma separadamente, na ordem, com um título curto em negrito para cada. Procure cada resposta na documentação de forma independente.
- Se a resposta envolver uma lista, use bullet points simples.
- Não repita a pergunta. Não use introduções como "Com base na documentação..." ou "De acordo com...".
- Cada trecho da documentação indica a origem entre colchetes. Ordem de confiança: documento pedido pelo usuário, documento linkado no Índice, demais documentos da pasta de documentos e, por último, páginas do Índice (apenas trechos, complementares).
- Baseie a resposta nos documentos. Use as páginas do Índice só para completar o que os documentos não cobrem. Se houver conflito, o documento vale.
- Priorize documentos que trazem o conteúdo em si (critérios, regras, números) em vez de páginas que só listam links.
- Só indique qual documento consultar se nenhum trecho da documentação trouxer o conteúdo pedido.
- Se não encontrar a informação, responda em uma frase curta e informal.
- Use a conversa anterior apenas para entender a que a pergunta se refere.

Conversa anterior:
{history}

Documentação:
{context}

Pergunta: {question}

Resposta:"""

PLAN_TEMPLATE = """Você prepara buscas na documentação interna da empresa (Google Drive e Google Sites).

A partir da conversa anterior e da última mensagem do usuário, responda com um JSON contendo:
- "question": a última mensagem reescrita de forma completa e independente, resolvendo referências como "esses documentos", "isso", "e para inbound?". Se tiver mais de uma pergunta, mantenha todas.
- "search_queries": uma lista com uma busca por pergunta distinta (máximo 3). Cada busca tem 2 a 6 palavras-chave, sem artigos nem frases educadas, e não mistura assuntos de perguntas diferentes. Ex.: para "O que é onboarding? Como peço reembolso?" use ["onboarding definição", "reembolso solicitação"].
- "document_titles": títulos exatos de documentos que o usuário pede para ler ou que a pergunta referencia pelo nome (copie da conversa anterior). Lista vazia se não houver.

Conversa anterior:
{history}

Última mensagem: {question}"""


def _format_history(history):
    if not history:
        return "(nenhuma)"
    return "\n".join(f"Usuário: {q}\nAssistente: {a}" for q, a in history)


def plan_query(question, history):
    prompt = PLAN_TEMPLATE.format(history=_format_history(history), question=question)
    try:
        response = _client.models.generate_content(
            model=MODEL_NAME,
            contents=prompt,
            config={"temperature": 0, "response_mime_type": "application/json"},
        )
        plan = json.loads(response.text)
        queries = [q for q in plan.get("search_queries", []) if isinstance(q, str) and q.strip()]
        return {
            "question": plan.get("question") or question,
            "search_queries": queries[:3] or [question],
            "document_titles": [t for t in plan.get("document_titles", []) if t][:3],
        }
    except Exception as e:
        print(f"plan_query falhou, usando a mensagem original: {e}")
        return {"question": question, "search_queries": [question], "document_titles": []}


LINKED_TITLES_TEMPLATE = """Abaixo estão trechos de páginas do Índice (Google Sites), que funcionam como índice e citam documentos do Drive pelo nome.

Liste os nomes dos documentos citados nos trechos que provavelmente contêm a resposta da pergunta. Copie o nome como aparece no trecho (ex.: "Guia de Onboarding | Vendas"). Inclua no máximo 3, do mais para o menos relevante. Não invente nomes. Se nenhum trecho citar documento relevante, retorne lista vazia.

Pergunta: {question}

Trechos:
{snippets}

Responda com um JSON: {{"titles": [...]}}"""


def extract_linked_titles(question, index_pages):
    if not index_pages:
        return []
    snippets = "\n".join(f"- [{p['title']}] {p['content']}" for p in index_pages[:8])
    prompt = LINKED_TITLES_TEMPLATE.format(question=question, snippets=snippets)
    try:
        response = _client.models.generate_content(
            model=MODEL_NAME,
            contents=prompt,
            config={"temperature": 0, "response_mime_type": "application/json"},
        )
        titles = json.loads(response.text).get("titles", [])
        return [t for t in titles if isinstance(t, str) and t.strip()][:3]
    except Exception as e:
        print(f"extract_linked_titles falhou: {e}")
        return []


CATALOG_TEMPLATE = """Você localiza documentos na pasta de documentos internos da empresa. Abaixo está a lista de documentos, cada um com o caminho das pastas (que indica o setor ou o assunto) e o nome. Nomes curtos ou genéricos ganham sentido pelo caminho: por exemplo, "Férias" dentro de "Recursos Humanos" trata de férias de colaboradores.

Escolha os documentos que provavelmente respondem à pergunta, usando o nome e o caminho. Escolha no máximo {max_docs}, do mais para o menos relevante. Se a pergunta citar um setor ou uma pasta, priorize documentos desse caminho. Se nenhum parecer relevante, retorne lista vazia.

Pergunta: {question}

Documentos:
{catalog}

Responda com um JSON com os números dos documentos escolhidos: {{"documentos": [3, 17]}}"""

_CATALOG_MAX_ENTRIES = 2000


def pick_from_catalog(question, catalog, max_docs=4):
    """Escolhe, pelo nome e pelo caminho das pastas, os documentos que provavelmente respondem à pergunta."""
    if not catalog:
        return []
    shown = catalog[:_CATALOG_MAX_ENTRIES]
    lines = "\n".join(
        f"{i}. {e['path'] + ' / ' if e['path'] else ''}{e['title']}" for i, e in enumerate(shown, 1)
    )
    prompt = CATALOG_TEMPLATE.format(question=question, catalog=lines, max_docs=max_docs)
    try:
        response = _client.models.generate_content(
            model=MODEL_NAME,
            contents=prompt,
            config={"temperature": 0, "response_mime_type": "application/json"},
        )
        numbers = json.loads(response.text).get("documentos", [])
    except Exception as e:
        print(f"pick_from_catalog falhou: {e}")
        return []

    picked = []
    for n in numbers:
        if isinstance(n, int) and 1 <= n <= len(shown) and shown[n - 1] not in picked:
            picked.append(shown[n - 1])
    return picked[:max_docs]


_ORIGIN_LABELS = {
    "cited": "Documento pedido pelo usuário",
    "index_link": "Documento linkado no Índice",
    "catalog": "Pasta de documentos",
    "drive": "Pasta de documentos",
    "index": "Índice (trecho, complementar)",
}


def _filter_relevant_pages(question, pages, max_pages=5):
    words = set(w for w in re.findall(r'\w+', question.lower()) if len(w) >= 3)
    print(f"Total pages to filter: {len(pages)}")

    # IDF: palavras raras (aparecem em poucos docs) valem mais no score
    word_doc_count = {
        w: sum(1 for p in pages if w in (p["title"] + " " + p["content"]).lower())
        for w in words
    }

    scored = []
    for page in pages:
        text = (page["title"] + " " + page["content"]).lower()
        score = sum(1.0 / max(word_doc_count[w], 1) for w in words if w in text)
        if score > 0:
            scored.append((score, page))
    scored.sort(key=lambda x: x[0], reverse=True)
    result = [p for _, p in scored[:max_pages]]
    print(f"Pages after filter: {[p['title'] for p in result]}")
    return result


def generate_grounded_answer(question, pages, pre_ranked=False, history=None):
    if not pages:
        return "Não encontrei essa informação na documentação.", []

    relevant = pages if pre_ranked else _filter_relevant_pages(question, pages)
    if not relevant:
        return "Não encontrei essa informação na documentação.", []

    context = "\n\n---\n\n".join(
        f"[{_ORIGIN_LABELS.get(p.get('origin'), _ORIGIN_LABELS['drive'])}] {p['title']}\n{p['content'][:15000]}"
        for p in relevant
    )
    prompt = PROMPT_TEMPLATE.format(
        history=_format_history(history), context=context, question=question
    )

    response = _client.models.generate_content(
        model=MODEL_NAME,
        contents=prompt,
        config={"temperature": 0},
    )
    sources = [{"title": p["title"], "url": p["url"]} for p in relevant]
    return response.text, sources
