import os
import io
import re
import json
import html
import time
from concurrent.futures import ThreadPoolExecutor

# v1 retorna 0 resultados para datastores do Workspace (Drive/Sites); v1alpha é o que o console usa
from google.cloud import discoveryengine_v1alpha as discoveryengine
from google.cloud import secretmanager
from google.oauth2 import credentials as oauth2_credentials
from google.auth.transport.requests import AuthorizedSession
from docx import Document as DocxDocument

PROJECT_ID = os.environ["PROJECT_ID"]
LOCATION = "global"

SITES_ENGINE_ID = os.environ.get("SITES_ENGINE_ID", "")
DRIVE_ENGINE_ID = os.environ.get("DRIVE_ENGINE_ID", "")

# Token OAuth do usuário (gerado por auth/get_token.py); Workspace não aceita service account
OAUTH_TOKEN_SECRET = os.environ.get("OAUTH_TOKEN_SECRET", "vertex-search-oauth-token")

# Quando definido, o Drive só é consultado dentro dessa pasta (e subpastas), via Drive API;
# o engine DRIVE_ENGINE_ID do Vertex AI Search, que indexa o Drive inteiro, é ignorado
DRIVE_FOLDER_ID = os.environ.get("DRIVE_FOLDER_ID", "")

MAX_FULL_DOCS = 8
MAX_DOC_CHARS = 15000

_FOLDER_MIME = "application/vnd.google-apps.folder"
_TREE_TTL_SECONDS = 10 * 60
_PARENTS_PER_QUERY = 30  # a Drive API não filtra por ancestral; consultamos por lotes de pastas
_tree_cache = {"at": 0.0, "root": None, "ids": [], "paths": {}}
_catalog_cache = {"at": 0.0, "root": None, "entries": []}
_COPY_PREFIX = re.compile(r"(?i)^(c[óo]pia de|copy of)\s+")

_DRIVE_API = "https://www.googleapis.com/drive/v3/files"
_EXPORT_MIME = {
    "application/vnd.google-apps.document": "text/plain",
    "application/vnd.google-apps.presentation": "text/plain",
    "application/vnd.google-apps.spreadsheet": "text/csv",
}
_DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def _load_oauth_credentials():
    sm = secretmanager.SecretManagerServiceClient()
    name = f"projects/{PROJECT_ID}/secrets/{OAUTH_TOKEN_SECRET}/versions/latest"
    data = json.loads(sm.access_secret_version(name=name).payload.data.decode("utf-8"))
    return oauth2_credentials.Credentials(
        token=None,
        refresh_token=data["refresh_token"],
        token_uri=data["token_uri"],
        client_id=data["client_id"],
        client_secret=data["client_secret"],
        scopes=data.get("scopes"),
    )


_CONTENT_SEARCH_SPEC = discoveryengine.SearchRequest.ContentSearchSpec(
    extractive_content_spec=discoveryengine.SearchRequest.ContentSearchSpec.ExtractiveContentSpec(
        max_extractive_answer_count=1,
    ),
    snippet_spec=discoveryengine.SearchRequest.ContentSearchSpec.SnippetSpec(
        return_snippet=True,
    ),
)


def _clean(text):
    # O conector devolve HTML escapado duas vezes (&amp;lt;b&amp;gt;)
    text = html.unescape(html.unescape(text))
    return re.sub(r"</?b>", "", text).strip()


def _extract_snippet(data):
    answers = data.get("extractive_answers", [])
    if answers and answers[0].get("content"):
        return _clean(answers[0]["content"])
    snippets = data.get("snippets", [])
    if snippets and snippets[0].get("snippet"):
        return _clean(snippets[0]["snippet"])
    return ""


def _docx_to_text(raw):
    doc = DocxDocument(io.BytesIO(raw))
    parts = [p.text for p in doc.paragraphs if p.text.strip()]
    for table in doc.tables:
        for row in table.rows:
            parts.append(" | ".join(cell.text.strip() for cell in row.cells))
    return "\n".join(parts)


def _fetch_full_text(session, file_id, mime_type):
    if mime_type in _EXPORT_MIME:
        resp = session.get(
            f"{_DRIVE_API}/{file_id}/export",
            params={"mimeType": _EXPORT_MIME[mime_type]},
            timeout=20,
        )
        resp.raise_for_status()
        return resp.text
    if mime_type == _DOCX_MIME:
        resp = session.get(
            f"{_DRIVE_API}/{file_id}",
            params={"alt": "media", "supportsAllDrives": "true"},
            timeout=20,
        )
        resp.raise_for_status()
        return _docx_to_text(resp.content)
    return None


def _search_engine(client, question, user_email, engine_id, top_k):
    serving_config = (
        f"projects/{PROJECT_ID}/locations/{LOCATION}"
        f"/collections/default_collection"
        f"/engines/{engine_id}"
        f"/servingConfigs/default_search"
    )
    request = discoveryengine.SearchRequest(
        serving_config=serving_config,
        query=question,
        page_size=top_k,
        user_pseudo_id=user_email,
        content_search_spec=_CONTENT_SEARCH_SPEC,
    )
    response = client.search(request)
    print(f"Raw results from engine {engine_id}: {len(response.results)}")
    docs = []
    for result in response.results:
        doc = result.document
        data = doc.derived_struct_data
        if data.get("mime_type") == "application/google-sites-page":
            # O Drive devolve páginas do Sites com link de edição; o engine do Sites traz o link público
            continue
        snippet = _extract_snippet(data)
        if not snippet:
            print(f"  skipped (empty content): {data.get('title', 'no-title')}")
            continue
        docs.append({
            "id": doc.id,
            "mime_type": data.get("mime_type", ""),
            "title": data.get("title", "Documento"),
            "url": data.get("link", ""),
            "content": snippet,
        })
    return docs


def _enrich_with_full_text(session, docs):
    candidates = [
        d for d in docs if d["mime_type"] in _EXPORT_MIME or d["mime_type"] == _DOCX_MIME
    ][:MAX_FULL_DOCS]

    def fetch(d):
        try:
            text = _fetch_full_text(session, d["id"], d["mime_type"])
            if text and len(text.strip()) > len(d["content"]):
                d["content"] = text.strip()[:MAX_DOC_CHARS]
                print(f"  texto completo: {d['title']} ({len(d['content'])} chars)")
        except Exception as e:
            print(f"  falha ao baixar {d['title']}: {e}")

    with ThreadPoolExecutor(max_workers=MAX_FULL_DOCS) as pool:
        list(pool.map(fetch, candidates))


def _drive_list(session, params):
    resp = session.get(
        _DRIVE_API,
        params={"supportsAllDrives": "true", "includeItemsFromAllDrives": "true", **params},
        timeout=20,
    )
    resp.raise_for_status()
    return resp.json()


def _folder_tree(session, root_id):
    """IDs da pasta raiz e de todas as subpastas (cache curto, pois a árvore muda pouco)."""
    cache = _tree_cache
    if cache["root"] == root_id and time.time() - cache["at"] < _TREE_TTL_SECONDS:
        return cache["ids"]

    meta = session.get(
        f"{_DRIVE_API}/{root_id}",
        params={"fields": "driveId", "supportsAllDrives": "true"},
        timeout=15,
    )
    meta.raise_for_status()
    drive_id = meta.json().get("driveId")

    # Uma listagem de todas as pastas do drive compartilhado; os descendentes são calculados aqui
    params = {
        "q": f"mimeType = '{_FOLDER_MIME}' and trashed = false",
        "fields": "nextPageToken,files(id,name,parents)",
        "pageSize": 1000,
        "corpora": "drive" if drive_id else "allDrives",
    }
    if drive_id:
        params["driveId"] = drive_id

    children, names, parent_of = {}, {}, {}
    while True:
        data = _drive_list(session, params)
        for f in data.get("files", []):
            names[f["id"]] = f.get("name", "")
            for parent in f.get("parents", []):
                children.setdefault(parent, []).append(f["id"])
                parent_of.setdefault(f["id"], parent)
        if not data.get("nextPageToken"):
            break
        params["pageToken"] = data["nextPageToken"]

    ids, seen, queue = [root_id], {root_id}, [root_id]
    while queue:
        for child in children.get(queue.pop(), []):
            if child not in seen:
                seen.add(child)
                ids.append(child)
                queue.append(child)

    def path_of(folder_id):
        # Caminho relativo à pasta raiz ("Pessoas / Beneficios")
        parts = []
        while folder_id != root_id and folder_id in parent_of and len(parts) < 20:
            parts.append(names.get(folder_id, ""))
            folder_id = parent_of[folder_id]
        return " / ".join(reversed(parts))

    cache.update(at=time.time(), root=root_id, ids=ids, paths={f: path_of(f) for f in ids})
    print(f"Pasta {root_id}: {len(ids)} pastas (incluindo subpastas)")
    return ids


def _to_doc(f):
    return {
        "id": f["id"],
        "mime_type": f["mimeType"],
        "title": f["name"],
        "url": f.get("webViewLink", ""),
        "content": "",
    }


def _build_catalog(session, root_id, folder_ids):
    """Todos os documentos legíveis da árvore, com o caminho das pastas (cache curto).

    Nomes curtos ("Férias") só ganham sentido com o caminho ("Recursos Humanos"),
    então o catálogo é entregue ao Gemini para escolher documentos pelo nome e pasta.
    """
    cache = _catalog_cache
    if cache["root"] == root_id and time.time() - cache["at"] < _TREE_TTL_SECONDS:
        return cache["entries"]

    paths = _tree_cache["paths"]
    mimes = " or ".join(f"mimeType = '{m}'" for m in [*_EXPORT_MIME, _DOCX_MIME])
    chunks = [folder_ids[i:i + _PARENTS_PER_QUERY] for i in range(0, len(folder_ids), _PARENTS_PER_QUERY)]

    def run(chunk):
        parents = " or ".join(f"'{fid}' in parents" for fid in chunk)
        params = {
            "q": f"({parents}) and ({mimes}) and trashed = false and not name contains '_tmp_'",
            "fields": "nextPageToken,files(id,name,mimeType,webViewLink,parents)",
            "pageSize": 1000,
            "corpora": "allDrives",
        }
        files = []
        while True:
            data = _drive_list(session, params)
            files += data.get("files", [])
            if not data.get("nextPageToken"):
                return files
            params = {**params, "pageToken": data["nextPageToken"]}

    with ThreadPoolExecutor(max_workers=min(len(chunks), 8) or 1) as pool:
        batches = list(pool.map(run, chunks))

    entries = []
    for f in (f for batch in batches for f in batch):
        folder = next((p for p in f.get("parents", []) if p in paths), None)
        entries.append({**_to_doc(f), "path": paths.get(folder, "")})

    # "Cópia de X" só atrapalha quando o original X também está na pasta
    titles = {e["title"].strip().lower() for e in entries}
    entries = [
        e for e in entries
        if not (_COPY_PREFIX.match(e["title"]) and _COPY_PREFIX.sub("", e["title"]).strip().lower() in titles)
    ]
    entries.sort(key=lambda e: (e["path"], e["title"]))

    cache.update(at=time.time(), root=root_id, entries=entries)
    print(f"Catálogo: {len(entries)} documentos")
    return entries


def _list_files(session, q, folder_ids, page_size, order_by=None):
    """Lista arquivos (não pastas) que atendem a q. Com folder_ids, só dentro dessas pastas."""
    base = f"({q}) and trashed = false and mimeType != '{_FOLDER_MIME}' and not name contains '_tmp_'"
    params = {"fields": "files(id,name,mimeType,webViewLink)", "pageSize": page_size}
    if order_by:
        params["orderBy"] = order_by

    if folder_ids is None:
        return _drive_list(session, {**params, "q": base, "corpora": "allDrives"}).get("files", [])

    chunks = [folder_ids[i:i + _PARENTS_PER_QUERY] for i in range(0, len(folder_ids), _PARENTS_PER_QUERY)]

    def run(chunk):
        parents = " or ".join(f"'{fid}' in parents" for fid in chunk)
        return _drive_list(session, {**params, "q": f"{base} and ({parents})", "corpora": "allDrives"}).get("files", [])

    with ThreadPoolExecutor(max_workers=min(len(chunks), 8) or 1) as pool:
        # Cada lote vem ordenado por relevância; intercalar preserva o topo de cada um
        return _interleave(list(pool.map(run, chunks)))


def _find_by_title(session, title, limit=1, folder_ids=None):
    # Títulos vêm aproximados ("Guia de Onboarding | Vendas" vs "[EN] Guia de Onboarding - Processos de Vendas (Remoto).docx"),
    # então casamos por palavras
    words = [w for w in re.findall(r"\w+", title) if len(w) >= 3][:6]
    if not words:
        return []
    q = " and ".join(f"name contains '{w}'" for w in words)
    files = _list_files(session, q, folder_ids, page_size=10, order_by="modifiedTime desc")
    originals = [f for f in files if not re.match(r"(?i)^(c[óo]pia de|copy of)\b", f["name"])]
    matches = (originals or files)[:limit]
    if not matches:
        print(f"  título não encontrado no Drive: {title}")
    return [_to_doc(f) for f in matches]


def _search_folder(session, folder_ids, query, top_k):
    """Busca por conteúdo/nome dentro da pasta: todas as palavras; se nada vier, qualquer uma."""
    words = [w for w in re.findall(r"\w+", query) if len(w) >= 2][:6]
    if not words:
        return []
    for joiner in (" and ", " or "):
        q = joiner.join(f"fullText contains '{w}'" for w in words)
        files = _list_files(session, q, folder_ids, page_size=top_k)
        if files:
            return [_to_doc(f) for f in files[:top_k]]
    return []


def _interleave(lists):
    merged = []
    for i in range(max((len(l) for l in lists), default=0)):
        merged.extend(l[i] for l in lists if i < len(l))
    return merged


class DocSearch:
    """Busca em ordem de prioridade: citados > linkados no Index > Drive > páginas do Index."""

    def __init__(self, user_email):
        self.user_email = user_email
        creds = _load_oauth_credentials()
        self.client = discoveryengine.SearchServiceClient(credentials=creds)
        self.session = AuthorizedSession(creds)

    def _engine(self, engine_id, query, k, label):
        if not engine_id:
            return []
        try:
            found = _search_engine(self.client, query, self.user_email, engine_id, k)
            print(f"{label} search '{query}' returned {len(found)} results")
            return found
        except Exception as e:
            print(f"{label} search error '{query}': {e}")
            return []

    def _folder_ids(self):
        """None = Drive sem restrição; lista de IDs = só essas pastas. Falha propaga (não amplia a busca)."""
        return _folder_tree(self.session, DRIVE_FOLDER_ID) if DRIVE_FOLDER_ID else None

    def catalog(self):
        """Documentos da pasta com caminho, para o Gemini escolher por nome/pasta. Vazio sem pasta ou em falha."""
        if not DRIVE_FOLDER_ID:
            return []
        try:
            return _build_catalog(self.session, DRIVE_FOLDER_ID, self._folder_ids())
        except Exception as e:
            print(f"Falha ao montar o catálogo da pasta: {e}")
            return []

    def _folder_search(self, folder_ids, query, k):
        try:
            found = _search_folder(self.session, folder_ids, query, k)
            print(f"Drive (pasta) search '{query}' returned {len(found)} results")
            return found
        except Exception as e:
            print(f"Drive (pasta) search error '{query}': {e}")
            return []

    def search(self, queries, top_k=5):
        """Retorna (páginas do Index, docs do Drive), cada lista intercalada entre as perguntas."""
        print(f"Vertex AI Search | buscas: {queries}")
        k = top_k if len(queries) == 1 else 3
        jobs = [lambda q=q: self._engine(SITES_ENGINE_ID, q, k, "Sites") for q in queries]

        if DRIVE_FOLDER_ID:
            try:
                folder_ids = self._folder_ids()
                jobs += [lambda q=q: self._folder_search(folder_ids, q, k * 2) for q in queries]
            except Exception as e:
                print(f"Falha ao listar a pasta do Drive, busca no Drive ignorada: {e}")
                jobs += [lambda: [] for _ in queries]
        else:
            jobs += [lambda q=q: self._engine(DRIVE_ENGINE_ID, q, k * 2, "Drive") for q in queries]

        with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
            found = list(pool.map(lambda job: job(), jobs))
        n = len(queries)
        return _interleave(found[:n]), _interleave(found[n:])

    def find_titles(self, titles, per_title=1):
        if not titles:
            return []
        try:
            folder_ids = self._folder_ids()
        except Exception as e:
            print(f"Falha ao listar a pasta do Drive, busca por título ignorada: {e}")
            return []

        def lookup(title):
            try:
                return _find_by_title(self.session, title, per_title, folder_ids)
            except Exception as e:
                print(f"  falha ao buscar título '{title}': {e}")
                return []

        with ThreadPoolExecutor(max_workers=len(titles)) as pool:
            return _interleave(list(pool.map(lookup, titles)))

    def assemble(self, groups):
        """groups: lista de (origem, docs) em ordem de prioridade. Remove duplicatas e baixa texto completo."""
        seen, ordered = set(), []
        for origin, docs in groups:
            for d in docs:
                if d["id"] in seen or d["title"].startswith("_tmp_"):
                    continue
                seen.add(d["id"])
                ordered.append({**d, "origin": origin})
        _enrich_with_full_text(self.session, ordered)
        final = [d for d in ordered if d["content"]]
        print(f"Contexto final: {[(d['origin'], d['title']) for d in final]}")
        return final
