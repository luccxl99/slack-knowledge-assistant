import sys
import os
from unittest.mock import MagicMock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "worker"))

os.environ.setdefault("PROJECT_ID", "test-project")

import search_client  # noqa: E402

FOLDER = "application/vnd.google-apps.folder"


class FakeDrive:
    """Simula a Drive API: pastas 'root' > 'a' > 'b', mais uma pasta 'outra' fora da árvore."""

    def __init__(self, files):
        self.files = files
        self.queries = []

    def get(self, url, params=None, timeout=None):
        resp = MagicMock()
        if url.endswith("/root"):
            resp.json.return_value = {"driveId": "shared-1"}
        else:
            self.queries.append(params["q"])
            if params["q"].startswith(f"mimeType = '{FOLDER}'"):
                resp.json.return_value = {"files": [
                    {"id": "a", "name": "Pessoas", "parents": ["root"]},
                    {"id": "b", "name": "Beneficios", "parents": ["a"]},
                    {"id": "outra", "name": "Outra", "parents": ["raiz-de-outro"]},
                ]}
            else:
                resp.json.return_value = {"files": self.files}
        return resp


def _reset_cache():
    search_client._tree_cache.update(at=0.0, root=None, ids=[], paths={})
    search_client._catalog_cache.update(at=0.0, root=None, entries=[])


def test_folder_tree_includes_subfolders_only():
    _reset_cache()
    ids = search_client._folder_tree(FakeDrive([]), "root")
    assert set(ids) == {"root", "a", "b"}


def test_folder_tree_builds_paths_relative_to_root():
    _reset_cache()
    search_client._folder_tree(FakeDrive([]), "root")
    paths = search_client._tree_cache["paths"]
    assert paths == {"root": "", "a": "Pessoas", "b": "Pessoas / Beneficios"}


DOC = "application/vnd.google-apps.document"


def test_catalog_has_folder_path_and_drops_copies_of_existing_originals():
    _reset_cache()
    drive = FakeDrive([
        {"id": "1", "name": "Licenças", "mimeType": DOC, "webViewLink": "http://l", "parents": ["b"]},
        {"id": "2", "name": "Cópia de Licenças", "mimeType": DOC, "webViewLink": "", "parents": ["b"]},
        {"id": "3", "name": "Cópia de Só Cópia", "mimeType": DOC, "webViewLink": "", "parents": ["a"]},
        {"id": "4", "name": "Raiz", "mimeType": DOC, "webViewLink": "", "parents": ["root"]},
    ])
    ids = search_client._folder_tree(drive, "root")
    entries = search_client._build_catalog(drive, "root", ids)

    by_title = {e["title"]: e for e in entries}
    assert by_title["Licenças"]["path"] == "Pessoas / Beneficios"
    assert by_title["Licenças"]["url"] == "http://l"
    assert by_title["Raiz"]["path"] == ""
    assert "Cópia de Licenças" not in by_title  # o original existe
    assert "Cópia de Só Cópia" in by_title  # sem original, a cópia fica


def test_catalog_is_cached():
    _reset_cache()
    drive = FakeDrive([{"id": "1", "name": "Licenças", "mimeType": DOC, "webViewLink": "", "parents": ["b"]}])
    ids = search_client._folder_tree(drive, "root")
    search_client._build_catalog(drive, "root", ids)
    n = len(drive.queries)
    search_client._build_catalog(drive, "root", ids)
    assert len(drive.queries) == n


def test_folder_tree_is_cached():
    _reset_cache()
    drive = FakeDrive([])
    search_client._folder_tree(drive, "root")
    n = len(drive.queries)
    search_client._folder_tree(drive, "root")
    assert len(drive.queries) == n


def test_search_folder_restricts_query_to_folder_ids():
    drive = FakeDrive([{"id": "1", "name": "Guia", "mimeType": "application/vnd.google-apps.document", "webViewLink": "http://x"}])
    docs = search_client._search_folder(drive, ["root", "a"], "no-show definição", 5)
    assert [d["title"] for d in docs] == ["Guia"]
    q = drive.queries[0]
    assert "'root' in parents" in q and "'a' in parents" in q
    assert "fullText contains 'show'" in q


def test_search_folder_batches_parents_and_falls_back_to_any_word():
    drive = FakeDrive([])
    folder_ids = [f"f{i}" for i in range(search_client._PARENTS_PER_QUERY + 1)]
    assert search_client._search_folder(drive, folder_ids, "alpha beta", 5) == []
    # 2 lotes com "and" + 2 lotes com "or"
    assert len(drive.queries) == 4
    assert " and fullText" in drive.queries[0] and " or fullText" in drive.queries[-1]


def test_find_by_title_without_folder_keeps_global_search():
    drive = FakeDrive([{"id": "1", "name": "Guia de Onboarding", "mimeType": "x", "webViewLink": ""}])
    docs = search_client._find_by_title(drive, "Guia Onboarding Remoto", folder_ids=None)
    assert len(docs) == 1
    assert "in parents" not in drive.queries[0]


def test_find_by_title_prefers_original_over_copy_inside_folder():
    drive = FakeDrive([
        {"id": "1", "name": "Cópia de Guia de Onboarding", "mimeType": "x", "webViewLink": ""},
        {"id": "2", "name": "Guia de Onboarding", "mimeType": "x", "webViewLink": ""},
    ])
    docs = search_client._find_by_title(drive, "Guia Onboarding", folder_ids=["root"])
    assert docs[0]["id"] == "2"
    assert "'root' in parents" in drive.queries[0]
