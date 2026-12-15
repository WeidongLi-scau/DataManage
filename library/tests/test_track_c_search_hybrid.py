import hashlib
import json
import tempfile
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.db.models.lookups import IContains
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext

from library.models import (
    ArchiveGroup,
    Folder,
    GroupMembership,
    Material,
    MaterialCategory,
    MaterialTextChunk,
    MaterialVersion,
    PublicationMetadata,
    SearchSynonym,
)
from library.services import uploads as uploads_service
from library.services.search import (
    EMBEDDING_QUERY_TIMEOUT_SECONDS,
    HYBRID_EMBED_CACHE_TTL,
    HYBRID_QUERY_EMBED_CACHE_TTL,
    _apply_chunk_query_filters,
    _build_chunk_tsquery,
    _build_clause_tsqueries,
    build_hybrid_search_params,
    build_search_snippet,
    fetch_embedding,
    fetch_embeddings_batch,
    fetch_query_embedding,
    get_embedding_circuit_state,
    index_materials,
    index_versions,
    is_embedding_circuit_open,
    rebuild_search_index_all,
    reset_embedding_circuit,
    search_document_for_material,
    search_passages_page,
    sync_version_text_chunks,
)
from library.services.search import hybrid as hybrid_search
from library.services.search import meili as meili_search
from library.services.search import passages as passage_search

User = get_user_model()


def _has_icontains_lookup(node) -> bool:
    if isinstance(node, IContains):
        return True
    for child in getattr(node, "children", ()):
        if _has_icontains_lookup(child):
            return True
    return False


def _collect_raw_sqls(node) -> list[str]:
    found: list[str] = []
    sql = getattr(node, "sql", None)
    if isinstance(sql, str):
        found.append(sql)
    for child in getattr(node, "children", ()):
        found.extend(_collect_raw_sqls(child))
    lhs = getattr(node, "lhs", None)
    if lhs is not None:
        found.extend(_collect_raw_sqls(lhs))
    return found


class _ZeroArgReadResponse:
    def __init__(self, status: int, body: bytes):
        self.status = status
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _BoundedReadResponse:
    def __init__(self, status: int, body: bytes):
        self.status = status
        self._body = body
        self.read_limits: list[int | None] = []

    def read(self, n: int | None = None):
        self.read_limits.append(n)
        return self._body if n is None else self._body[:n]

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class TrackCSearchPassagesAndHybridTests(TestCase):
    def setUp(self):
        cache.clear()
        reset_embedding_circuit()
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self._override = override_settings(MEDIA_ROOT=self._tmpdir.name, MEILI_ENABLED=False)
        self._override.enable()
        self.addCleanup(self._override.disable)

        self.staff = User.objects.create_user(
            username="tc_staff", password="StrongPass!2026", is_staff=True, is_superuser=True
        )
        self.member = User.objects.create_user(username="tc_member", password="StrongPass!2026")
        self.outsider = User.objects.create_user(username="tc_outsider", password="StrongPass!2026")

        self.group_a = ArchiveGroup.objects.create(name="TrackCAlpha", is_public=False)
        self.group_b = ArchiveGroup.objects.create(name="TrackCBeta", is_public=False)
        GroupMembership.objects.create(user=self.member, group=self.group_a, role=GroupMembership.Role.CONTRIBUTOR)
        GroupMembership.objects.create(user=self.outsider, group=self.group_b, role=GroupMembership.Role.MANAGER)

        self.folder_a = Folder.objects.create(group=self.group_a, name="RootA", created_by=self.staff)
        self.cat = MaterialCategory.objects.create(name="Research", sort_order=1)

    def _create_material(
        self,
        *,
        title: str,
        groups=None,
        extracted_text: str = "Body text",
        record_type: str = Material.RecordType.MATERIAL,
    ) -> tuple[Material, MaterialVersion]:
        mat = Material.objects.create(
            title=title,
            folder=self.folder_a if (groups is None or self.group_a in groups) else None,
            category=self.cat,
            record_type=record_type,
            uploaded_by=self.staff,
        )
        mat.groups.set(groups or [self.group_a])
        ver = uploads_service.create_version(
            material=mat,
            uploaded_file=SimpleUploadedFile(f"{title}.txt", extracted_text.encode("utf-8"), content_type="text/plain"),
            user=self.staff,
            version_number=1,
        )
        ver.extracted_text = extracted_text
        ver.status = MaterialVersion.Status.READY
        ver.save(update_fields=["extracted_text", "status"])
        mat.current_version = ver
        mat.save(update_fields=["current_version"])
        sync_version_text_chunks(ver)
        return mat, ver

    def test_gin_filter_clauses_avoid_icontains_for_multiword_and_preserve_single_cjk_fallback(self):
        # Single-char CJK and C++ are indexable; single-char ASCII / punctuation remain unindexable
        self.assertEqual(_build_chunk_tsquery(["光"]), "'光'")
        self.assertEqual(_build_chunk_tsquery(["C++"]), "'csymplusplus'")
        self.assertIsNone(_build_chunk_tsquery(["a"]))
        self.assertIsNone(_build_chunk_tsquery(["@"]))

        with mock.patch.object(connection, "vendor", "postgresql"):
            # Pure indexable multi-word + CJK synonym clause -> pure GIN RawSQL, zero IContains
            qs_multi = _apply_chunk_query_filters(
                MaterialTextChunk.objects.all(),
                [["quantum computing", "量子计算", "qc"]],
            )
            self.assertFalse(_has_icontains_lookup(qs_multi.query.where))
            raw_sqls = _collect_raw_sqls(qs_multi.query.where)
            self.assertEqual(len(raw_sqls), 1)
            self.assertIn("to_tsvector('simple', search_tokens) @@ to_tsquery('simple', %s)", raw_sqls[0])

            # Algorithm symbol "C++" + synonyms -> pure GIN RawSQL, zero IContains
            qs_cpp = _apply_chunk_query_filters(
                MaterialTextChunk.objects.all(),
                [["C++", "cpp", "c plus plus"]],
            )
            self.assertFalse(_has_icontains_lookup(qs_cpp.query.where))
            self.assertEqual(len(_collect_raw_sqls(qs_cpp.query.where)), 1)

            # Mixed synonym clause: indexable "cpp" / "c plus plus" use GIN, unindexable "a" keeps icontains recall
            qs_mixed = _apply_chunk_query_filters(
                MaterialTextChunk.objects.all(),
                [["a", "cpp", "c plus plus"]],
            )
            self.assertTrue(_has_icontains_lookup(qs_mixed.query.where))
            self.assertEqual(len(_collect_raw_sqls(qs_mixed.query.where)), 1)
            # Only "a" should appear as an IContains lookup, NOT "c plus plus" or "cpp"
            icontains_rhs = []

            def _collect_icontains(node):
                if isinstance(node, IContains):
                    icontains_rhs.append(node.rhs)
                for ch in getattr(node, "children", ()):
                    _collect_icontains(ch)

            _collect_icontains(qs_mixed.query.where)
            self.assertEqual(icontains_rhs, ["a"])

            # Pure unindexable clause ("@" / "a") -> falls back to icontains, zero RawSQL
            qs_unindexable = _apply_chunk_query_filters(MaterialTextChunk.objects.all(), [["@"]])
            self.assertTrue(_has_icontains_lookup(qs_unindexable.query.where))
            self.assertEqual(_collect_raw_sqls(qs_unindexable.query.where), [])

            self.assertEqual(
                _build_clause_tsqueries([["@"], ["光"], ["quantum computing", "量子计算", "qc"]]),
                ["'光'", "('quantum':* & 'computing':*) | ('量子' & '子计' & '计算') | 'qc'"],
            )

        # SQLite path keeps icontains behavior intact
        with mock.patch.object(connection, "vendor", "sqlite"):
            qs_sqlite = _apply_chunk_query_filters(
                MaterialTextChunk.objects.all(),
                [["quantum computing", "量子计算"]],
            )
            self.assertTrue(_has_icontains_lookup(qs_sqlite.query.where))
            self.assertEqual(_collect_raw_sqls(qs_sqlite.query.where), [])

    def test_search_passages_page_postgresql_ts_rank_cd_pagination_and_sqlite_fallback(self):
        mat_a, ver_a = self._create_material(
            title="Alpha Photonics",
            groups=[self.group_a],
            extracted_text="Photonics lattice experiment.\fPhotonics lattice second page.",
        )
        mat_b, _ = self._create_material(
            title="Secret Photonics",
            groups=[self.group_b],
            extracted_text="Secret group B photonics lattice.",
        )

        # SQLite real execution: strict ACL + sorted results
        res_sqlite = search_passages_page("photonics", self.member, limit=10, offset=0)
        self.assertEqual(res_sqlite["total_items"], 2)
        self.assertEqual({item["material_id"] for item in res_sqlite["items"]}, {mat_a.pk})
        self.assertNotIn(mat_b.pk, {item["material_id"] for item in res_sqlite["items"]})

        # PostgreSQL ts_rank_cd path: true count > 500, exact offset slicing, monotonic score, deferred extracted_text
        chunk_high = (
            MaterialTextChunk.objects.filter(version=ver_a, seq=1)
            .select_related(
                "version", "version__material", "version__material__folder", "version__material__folder__group"
            )
            .first()
        )
        chunk_low = (
            MaterialTextChunk.objects.filter(version=ver_a, seq=0)
            .select_related(
                "version", "version__material", "version__material__folder", "version__material__folder__group"
            )
            .first()
        )
        chunk_high._ts_rank = 0.87654
        chunk_low._ts_rank = 0.0

        fake_qs = mock.MagicMock()
        fake_qs.count.return_value = 620
        fake_annotated = mock.MagicMock()
        fake_qs.annotate.return_value = fake_annotated
        fake_annotated.select_related.return_value = fake_annotated
        fake_annotated.defer.return_value = fake_annotated
        fake_annotated.prefetch_related.return_value = fake_annotated
        fake_ordered = mock.MagicMock()
        fake_annotated.order_by.return_value = fake_ordered
        fake_ordered.__getitem__.return_value = [chunk_high, chunk_low]

        with (
            mock.patch.object(connection, "vendor", "postgresql"),
            mock.patch("library.services.search.passages._apply_chunk_query_filters", return_value=fake_qs),
        ):
            pg_res = search_passages_page("photonics lattice", self.member, limit=20, offset=520)

        self.assertEqual(pg_res["total_items"], 620)
        self.assertEqual(pg_res["offset"], 520)
        self.assertEqual(len(pg_res["items"]), 2)
        self.assertEqual(pg_res["items"][0]["score"], 0.8765)
        self.assertEqual(pg_res["items"][1]["score"], 0.0001)
        fake_annotated.defer.assert_called_once_with("version__extracted_text")
        fake_annotated.order_by.assert_called_once_with("-_ts_rank", "version_id", "seq")
        fake_ordered.__getitem__.assert_called_once_with(slice(520, 540))
        annotate_expr = fake_qs.annotate.call_args.kwargs["_ts_rank"]
        self.assertIn("ts_rank_cd(to_tsvector('simple', search_tokens), to_tsquery('simple', %s))", annotate_expr.sql)

        # Offset >= total_items returns empty items with true total_items without running slice query
        fake_qs.annotate.reset_mock()
        with (
            mock.patch.object(connection, "vendor", "postgresql"),
            mock.patch("library.services.search.passages._apply_chunk_query_filters", return_value=fake_qs),
        ):
            pg_past_end = search_passages_page("photonics lattice", self.member, limit=20, offset=620)
        self.assertEqual(pg_past_end["total_items"], 620)
        self.assertEqual(pg_past_end["items"], [])
        fake_qs.annotate.assert_not_called()

        # Single-char CJK ("光") matches on SQLite; pure unindexable query ("@") on PG falls back to bounded scoring
        self._create_material(title="Optics", groups=[self.group_a], extracted_text="光学与光路设计")
        self._create_material(title="SymbolFallback", groups=[self.group_a], extracted_text="Marker @ token")
        res_cjk = search_passages_page("光", self.member, limit=10, offset=0)
        self.assertEqual(res_cjk["total_items"], 1)
        with mock.patch.object(connection, "vendor", "postgresql"):
            res_unindexable = search_passages_page("@", self.member, limit=10, offset=0)
        self.assertEqual(res_unindexable["total_items"], 1)

    def test_fetch_extracted_text_windows_and_matched_pages_edge_cases(self):
        from library.services.search.passages import fetch_extracted_text_windows_and_matched_pages

        # Empty query or empty version lists short-circuit with zero queries
        with CaptureQueriesContext(connection) as empty_ctx:
            self.assertEqual(fetch_extracted_text_windows_and_matched_pages([], [], "photonics"), ({}, {}))
            self.assertEqual(fetch_extracted_text_windows_and_matched_pages([1], [1], "   "), ({}, {}))
        self.assertEqual(len(empty_ctx), 0)

        _, ver_pdf = self._create_material(
            title="Mixed PDF",
            groups=[self.group_a],
            extracted_text="Intro page.\fPhotonics hit on page two.\fPhotonics hit on page three.",
        )
        MaterialTextChunk.objects.filter(version=ver_pdf, seq=0).update(page_number=1)
        MaterialTextChunk.objects.filter(version=ver_pdf, seq=1).update(page_number=2)
        MaterialTextChunk.objects.filter(version=ver_pdf, seq=2).update(page_number=3)

        _, ver_unchunked = self._create_material(
            title="Legacy Unchunked",
            groups=[self.group_a],
            extracted_text="Legacy unchunked photonics payload",
        )
        MaterialTextChunk.objects.filter(version=ver_unchunked).delete()

        # Combined call returns snippet windows for both chunked & unchunked and matched pages for PDF
        snips, pages = fetch_extracted_text_windows_and_matched_pages(
            [ver_pdf.pk, ver_unchunked.pk], [ver_pdf.pk], "photonics"
        )
        self.assertIn("Photonics", snips[ver_pdf.pk])
        self.assertIn("photonics", snips[ver_unchunked.pk])
        self.assertEqual(pages[ver_pdf.pk]["matched_page"], 2)
        self.assertEqual(pages[ver_pdf.pk]["matched_page_count"], 2)
        self.assertEqual(pages[ver_pdf.pk]["matched_pages"], [2, 3])
        self.assertNotIn(ver_unchunked.pk, pages)

        # Unindexable '@' query still works without crashing on either backend
        _, ver_sym = self._create_material(
            title="Symbol Doc",
            groups=[self.group_a],
            extracted_text="Header.\fMarker @ symbol on page 2.",
        )
        MaterialTextChunk.objects.filter(version=ver_sym, seq=1).update(page_number=2)
        sym_snips, sym_pages = fetch_extracted_text_windows_and_matched_pages([ver_sym.pk], [ver_sym.pk], "@")
        self.assertIn("@", sym_snips[ver_sym.pk])
        self.assertEqual(sym_pages[ver_sym.pk]["matched_page"], 2)

        # Cross-page multi-term query: no single page matches all clauses, yet snippet window still resolves
        mat_cross, ver_cross = self._create_material(
            title="Cross Page Multi Term",
            groups=[self.group_a],
            extracted_text="quantum annealing optimization\fphotonic waveguide modulation",
        )
        cross_snips, cross_pages = fetch_extracted_text_windows_and_matched_pages(
            [ver_cross.pk], [ver_cross.pk], "quantum photonic"
        )
        self.assertIn(ver_cross.pk, cross_snips)
        self.assertNotIn(ver_cross.pk, cross_pages)
        cross_snippet, _ = build_search_snippet(
            mat_cross, "quantum photonic", extracted_text=cross_snips.get(ver_cross.pk, "")
        )
        self.assertIn("<mark", cross_snippet)

        # Synonym on page 1 + literal query on page 2: matched_pages keeps [1, 2], snippet picks literal page 2
        SearchSynonym.objects.update_or_create(
            term="large language model", defaults={"synonyms": "LLM", "is_active": True}
        )
        mat_syn, ver_syn = self._create_material(
            title="Synonym Order Paper",
            groups=[self.group_a],
            extracted_text="large language model survey\fEvaluating LLM benchmarks",
        )
        syn_snips, syn_pages = fetch_extracted_text_windows_and_matched_pages([ver_syn.pk], [ver_syn.pk], "LLM")
        self.assertEqual(syn_pages[ver_syn.pk]["matched_pages"], [1, 2])
        self.assertIn("LLM", syn_snips[ver_syn.pk])
        syn_snippet, _ = build_search_snippet(mat_syn, "LLM", extracted_text=syn_snips.get(ver_syn.pk, ""))
        self.assertIn("<mark", syn_snippet)

        # Mixed unindexable + indexable cross-page ('@ C++') + NULL page_number chunk mixed with paginated chunk
        mat_mix, ver_mix = self._create_material(
            title="Mixed Symbol Paper",
            groups=[self.group_a],
            extracted_text="contact @ admin\fmodern C++ kernel",
        )
        MaterialTextChunk.objects.filter(version=ver_mix, seq=0).update(page_number=None)
        mix_snips, mix_pages = fetch_extracted_text_windows_and_matched_pages([ver_mix.pk], [ver_mix.pk], "@ C++")
        self.assertIn(ver_mix.pk, mix_snips)
        self.assertNotIn(ver_mix.pk, mix_pages)
        mix_snippet, _ = build_search_snippet(mat_mix, "@ C++", extracted_text=mix_snips.get(ver_mix.pk, ""))
        self.assertIn("<mark", mix_snippet)

        # NULL page_number chunk matching alongside paginated chunk returns only non-NULL page numbers
        null_snips, null_pages = fetch_extracted_text_windows_and_matched_pages([ver_mix.pk], [ver_mix.pk], "C++")
        self.assertIn("C++", null_snips[ver_mix.pk])
        self.assertEqual(null_pages[ver_mix.pk]["matched_pages"], [2])

    def test_suggested_metadata_queue_locked_grandparent_and_cycle_guard(self):
        from library.permissions import _material_is_locked
        from library.services.material_ops.suggested_metadata import collect_suggested_metadata_queue_entries

        gp_locked = Folder.objects.create(group=self.group_a, name="LockedGP", is_locked=True, created_by=self.staff)
        parent = Folder.objects.create(group=self.group_a, name="MidFolder", parent=gp_locked, created_by=self.staff)
        leaf = Folder.objects.create(group=self.group_a, name="LeafFolder", parent=parent, created_by=self.staff)
        mat_deep, ver_deep = self._create_material(title="deep_scan_001.pdf", groups=[self.group_a])
        mat_deep.folder = leaf
        mat_deep.save(update_fields=["folder"])
        ver_deep.suggested_metadata = {"title": "Deep Locked Grandparent Title", "source": "pdf"}
        ver_deep.save(update_fields=["suggested_metadata"])

        # Unlocked 2-node cycle (defensive DB state check)
        cyc_a = Folder.objects.create(group=self.group_a, name="CycA", created_by=self.staff)
        cyc_b = Folder.objects.create(group=self.group_a, name="CycB", parent=cyc_a, created_by=self.staff)
        Folder.objects.filter(pk=cyc_a.pk).update(parent=cyc_b)
        mat_cyc, ver_cyc = self._create_material(title="cyc_scan_002.pdf", groups=[self.group_a])
        mat_cyc.folder = cyc_b
        mat_cyc.save(update_fields=["folder"])
        ver_cyc.suggested_metadata = {"title": "Cyclic Folder Title", "source": "pdf"}
        ver_cyc.save(update_fields=["suggested_metadata"])

        entries = collect_suggested_metadata_queue_entries(self.staff, group_id=self.group_a.pk)
        by_id = {e["material"].pk: e for e in entries}
        self.assertIn(mat_deep.pk, by_id)
        self.assertIn(mat_cyc.pk, by_id)
        self.assertTrue(by_id[mat_deep.pk]["is_locked"])
        self.assertEqual(by_id[mat_deep.pk]["is_locked"], _material_is_locked(mat_deep))
        self.assertFalse(by_id[mat_cyc.pk]["is_locked"])
        self.assertEqual(by_id[mat_cyc.pk]["is_locked"], _material_is_locked(mat_cyc))

    def test_fetch_embeddings_batch_openai_cache_ollama_fallback_and_dimensions_flag(self):
        requests_seen: list[tuple[str, dict]] = []

        def fake_urlopen(req, timeout=None):
            body = json.loads(req.data.decode("utf-8"))
            requests_seen.append((req.full_url, body))
            if req.full_url.rstrip("/").endswith("/api/embeddings"):
                return _ZeroArgReadResponse(200, json.dumps({"embedding": [0.9, 0.8, 0.7]}).encode("utf-8"))
            inputs = body["input"]
            # Return out-of-order indices to verify index sorting
            data = [{"index": idx, "embedding": [float(idx + 1), 0.5, 0.25]} for idx in reversed(range(len(inputs)))]
            return _BoundedReadResponse(200, json.dumps({"data": data}).encode("utf-8"))

        with (
            override_settings(
                SEMANTIC_SEARCH_ENABLED=True,
                EMBEDDING_API_URL="https://embed.local/v1/embeddings",
                EMBEDDING_MODEL="bge-m3",
                EMBEDDING_DIMENSIONS=3,
                EMBEDDING_SEND_DIMENSIONS=False,
            ),
            mock.patch("library.services.search.hybrid.urllib.request.urlopen", side_effect=fake_urlopen),
        ):
            # 3 distinct texts + 1 blank + 1 whitespace duplicate, batch_size=2 -> 2 HTTP batch calls
            vecs = fetch_embeddings_batch(
                ["alpha text", "", "beta text", "alpha   text", "gamma text"],
                batch_size=2,
                use_cache=True,
            )
            self.assertEqual(len(vecs), 5)
            self.assertIsNone(vecs[1])
            self.assertEqual(vecs[0], vecs[3])
            self.assertEqual(vecs[0], [1.0, 0.5, 0.25])
            self.assertEqual(vecs[2], [2.0, 0.5, 0.25])
            self.assertEqual(vecs[4], [1.0, 0.5, 0.25])
            self.assertEqual(len(requests_seen), 2)
            self.assertNotIn("dimensions", requests_seen[0][1])

            # Cache key format check & warm cache hit skips HTTP for cached texts
            model_hash = hashlib.sha256(b"bge-m3").hexdigest()[:16]
            alpha_key = f"teaminfo:emb:v1:{model_hash}:3:{hashlib.sha256(b'alpha text').hexdigest()}"
            self.assertEqual(cache.get(alpha_key), [1.0, 0.5, 0.25])

            requests_seen.clear()
            vecs_cached = fetch_embeddings_batch(["alpha text", "delta text"], use_cache=True)
            self.assertEqual(vecs_cached[0], [1.0, 0.5, 0.25])
            self.assertEqual(vecs_cached[1], [1.0, 0.5, 0.25])
            self.assertEqual(len(requests_seen), 1)
            self.assertEqual(requests_seen[0][1]["input"], ["delta text"])

        # EMBEDDING_SEND_DIMENSIONS=True includes dimensions in OpenAI payload
        requests_seen.clear()
        with (
            override_settings(
                SEMANTIC_SEARCH_ENABLED=True,
                EMBEDDING_API_URL="https://embed.local/v1/embeddings",
                EMBEDDING_MODEL="bge-m3",
                EMBEDDING_DIMENSIONS=3,
                EMBEDDING_SEND_DIMENSIONS=True,
            ),
            mock.patch("library.services.search.hybrid.urllib.request.urlopen", side_effect=fake_urlopen),
        ):
            fetch_embeddings_batch(["send dims text"], use_cache=False)
            self.assertEqual(requests_seen[0][1]["dimensions"], 3)

        # Ollama /api/embeddings falls back to per-item {"prompt": ...}
        requests_seen.clear()
        with (
            override_settings(
                SEMANTIC_SEARCH_ENABLED=True,
                EMBEDDING_API_URL="http://ollama.local:11434/api/embeddings",
                EMBEDDING_MODEL="nomic-embed-text",
                EMBEDDING_DIMENSIONS=3,
            ),
            mock.patch("library.services.search.hybrid.urllib.request.urlopen", side_effect=fake_urlopen),
        ):
            ollama_vecs = fetch_embeddings_batch(["one", "two"], use_cache=False)
            self.assertEqual(ollama_vecs, [[0.9, 0.8, 0.7], [0.9, 0.8, 0.7]])
            self.assertEqual(len(requests_seen), 2)
            self.assertEqual(requests_seen[0][1]["prompt"], "one")
            self.assertEqual(requests_seen[1][1]["prompt"], "two")

    def test_fetch_query_embedding_cache_timeout_and_mock_preservation(self):
        self.assertEqual(EMBEDDING_QUERY_TIMEOUT_SECONDS, 2)
        self.assertEqual(HYBRID_EMBED_CACHE_TTL, 604800)
        self.assertEqual(HYBRID_QUERY_EMBED_CACHE_TTL, 60)

        # Default TESTING=True bypasses query cache and delegates through hybrid.fetch_embedding
        with (
            override_settings(
                SEMANTIC_SEARCH_ENABLED=True,
                EMBEDDING_API_URL="https://embed.local/v1/embeddings",
                EMBEDDING_MODEL="m1",
                EMBEDDING_DIMENSIONS=3,
            ),
            mock.patch("library.services.search.hybrid.fetch_embedding", return_value=[0.1, 0.2, 0.3]) as m_fetch,
        ):
            v1 = fetch_query_embedding("quantum optics")
            v2 = fetch_query_embedding("quantum optics")
            params = build_hybrid_search_params("quantum optics", semantic_ratio=0.6)
            self.assertEqual(v1, [0.1, 0.2, 0.3])
            self.assertEqual(v2, [0.1, 0.2, 0.3])
            self.assertEqual(params["vector"], [0.1, 0.2, 0.3])
            self.assertEqual(m_fetch.call_count, 3)
            self.assertEqual(m_fetch.call_args.kwargs["timeout"], 2.0)

        # Explicit use_cache=True populates and hits teaminfo:qemb:v1:...
        with (
            override_settings(
                SEMANTIC_SEARCH_ENABLED=True,
                EMBEDDING_API_URL="https://embed.local/v1/embeddings",
                EMBEDDING_MODEL="m1",
                EMBEDDING_DIMENSIONS=3,
            ),
            mock.patch("library.services.search.hybrid.fetch_embedding", return_value=[0.4, 0.5, 0.6]) as m_fetch,
        ):
            self.assertEqual(fetch_query_embedding("cached query", use_cache=True), [0.4, 0.5, 0.6])
            self.assertEqual(fetch_query_embedding("cached query", use_cache=True), [0.4, 0.5, 0.6])
            self.assertEqual(m_fetch.call_count, 1)

        model_hash = hashlib.sha256(b"m1").hexdigest()[:16]
        q_key = f"teaminfo:qemb:v1:{model_hash}:3:{hashlib.sha256(b'cached query').hexdigest()}"
        self.assertEqual(cache.get(q_key), [0.4, 0.5, 0.6])

    def test_response_byte_cap_and_embedding_circuit_breaker(self):
        oversized_single = json.dumps({"embedding": [0.1, 0.2, 0.3], "pad": "x" * 200}).encode("utf-8")
        oversized_batch = json.dumps({"data": [{"index": 0, "embedding": [0.1, 0.2, 0.3]}], "pad": "x" * 200}).encode(
            "utf-8"
        )

        # 0-arg read() mock compatibility + byte cap rejection
        with (
            override_settings(
                SEMANTIC_SEARCH_ENABLED=True,
                EMBEDDING_API_URL="https://embed.local/v1/embeddings",
                EMBEDDING_DIMENSIONS=3,
                EMBEDDING_MAX_RESPONSE_BYTES=100,
            ),
            mock.patch(
                "library.services.search.hybrid.urllib.request.urlopen",
                return_value=_ZeroArgReadResponse(200, oversized_single),
            ),
        ):
            self.assertIsNone(fetch_embedding("oversized single"))

        with (
            override_settings(
                SEMANTIC_SEARCH_ENABLED=True,
                EMBEDDING_API_URL="https://embed.local/v1/embeddings",
                EMBEDDING_DIMENSIONS=3,
                EMBEDDING_MAX_RESPONSE_BYTES=100,
            ),
            mock.patch(
                "library.services.search.hybrid.urllib.request.urlopen",
                return_value=_BoundedReadResponse(200, oversized_batch),
            ),
        ):
            self.assertEqual(fetch_embeddings_batch(["oversized batch"], use_cache=False), [None])

        reset_embedding_circuit()
        self.assertFalse(is_embedding_circuit_open())

        # Circuit breaker trips after threshold=5 consecutive failures and fails fast
        with (
            override_settings(
                SEMANTIC_SEARCH_ENABLED=True,
                EMBEDDING_API_URL="https://embed.local/v1/embeddings",
                EMBEDDING_DIMENSIONS=3,
                EMBEDDING_CB_FAILURE_THRESHOLD=5,
                EMBEDDING_CB_OPEN_SECONDS=30,
            ),
            mock.patch(
                "library.services.search.hybrid.urllib.request.urlopen",
                side_effect=TimeoutError("emb timeout"),
            ) as m_open,
        ):
            for idx in range(5):
                self.assertIsNone(fetch_embedding(f"fail-{idx}"))
            self.assertEqual(m_open.call_count, 5)
            self.assertTrue(is_embedding_circuit_open())
            state = get_embedding_circuit_state()
            self.assertEqual(state["state"], "open")
            self.assertGreaterEqual(state["failure_count"], 5)

            # Open circuit skips urlopen for single, batch, query, and hybrid params
            self.assertIsNone(fetch_embedding("fast-fail"))
            self.assertEqual(fetch_embeddings_batch(["a", "b"], use_cache=False), [None, None])
            self.assertIsNone(fetch_query_embedding("fast-fail-query"))
            self.assertEqual(build_hybrid_search_params("fast-fail-query"), {})
            self.assertEqual(m_open.call_count, 5)

        reset_embedding_circuit()
        self.assertFalse(is_embedding_circuit_open())
        self.assertEqual(get_embedding_circuit_state()["state"], "closed")

    def test_meili_unset_sentinel_batch_embeddings_and_sql_query_budget(self):
        mats = []
        vers = []
        for idx in range(15):
            mat, ver = self._create_material(
                title=f"VecMat-{idx}",
                groups=[self.group_a],
                extracted_text=f"Vector document body {idx}",
                record_type=Material.RecordType.PUBLICATION if idx < 3 else Material.RecordType.MATERIAL,
            )
            if idx < 3:
                PublicationMetadata.objects.create(material=mat, authors="Ada Lovelace", publication_year=2025)
            mats.append(mat)
            vers.append(ver)

        # Direct search_document_for_material with vector=None or vector=[...] never calls fetch_embedding
        with (
            override_settings(SEMANTIC_SEARCH_ENABLED=True, EMBEDDING_API_URL="https://embed.local/v1/embeddings"),
            mock.patch("library.services.search.meili.fetch_embedding") as m_single,
        ):
            doc_none = search_document_for_material(mats[0], vector=None)
            self.assertNotIn("_vectors", doc_none)
            doc_vec = search_document_for_material(mats[0], vector=[0.1, 0.2, 0.3])
            self.assertEqual(doc_vec["_vectors"], {"default": [0.1, 0.2, 0.3]})
            m_single.assert_not_called()

            # Default vector=_UNSET calls fetch_embedding once
            m_single.return_value = [0.7, 0.8, 0.9]
            doc_default = search_document_for_material(mats[0])
            self.assertEqual(doc_default["_vectors"], {"default": [0.7, 0.8, 0.9]})
            m_single.assert_called_once()

        # index_versions & index_materials call fetch_embeddings_batch once per batch (no per-doc fallback on None)
        put_ok = mock.MagicMock(status_code=202)
        put_ok.json.return_value = {"taskUid": 1}
        get_ok = mock.MagicMock(status_code=200)
        get_ok.json.return_value = {"status": "succeeded"}
        post_ok = mock.MagicMock(status_code=202)
        post_ok.json.return_value = {"taskUid": 2}
        patch_ok = mock.MagicMock(status_code=202)
        patch_ok.json.return_value = {"taskUid": 3}
        del_ok = mock.MagicMock(status_code=202)
        del_ok.json.return_value = {"taskUid": 4}

        meili_search.reset_meili_circuit()
        meili_search._ENSURED_INDEX_KEYS.clear()
        with (
            override_settings(
                MEILI_ENABLED=True,
                SEMANTIC_SEARCH_ENABLED=True,
                EMBEDDING_API_URL="https://embed.local/v1/embeddings",
                EMBEDDING_DIMENSIONS=3,
            ),
            mock.patch("library.services.search.requests.get", return_value=get_ok),
            mock.patch("library.services.search.requests.post", return_value=post_ok),
            mock.patch("library.services.search.requests.put", return_value=put_ok) as put_mock,
            mock.patch("library.services.search.hybrid.fetch_embedding") as single_mock,
            mock.patch(
                "library.services.search.hybrid.fetch_embeddings_batch",
                side_effect=lambda texts, **kw: [[0.2, 0.4, 0.6] if i % 2 == 0 else None for i in range(len(texts))],
            ) as batch_mock,
        ):
            index_versions(vers[:4], chunk_size=4)
            self.assertEqual(batch_mock.call_count, 1)
            single_mock.assert_not_called()
            docs_ver = put_mock.call_args.kwargs["json"]
            self.assertEqual(docs_ver[0]["_vectors"], {"default": [0.2, 0.4, 0.6]})
            self.assertNotIn("_vectors", docs_ver[1])

            batch_mock.reset_mock()
            put_mock.reset_mock()
            index_materials(mats[:4], chunk_size=4)
            self.assertEqual(batch_mock.call_count, 1)
            single_mock.assert_not_called()
            docs_mat = json.loads(put_mock.call_args.kwargs["data"].decode("utf-8"))
            self.assertEqual(docs_mat[0]["_vectors"], {"default": [0.2, 0.4, 0.6]})
            self.assertNotIn("_vectors", docs_mat[1])

        # rebuild_search_index_all with semantic search enabled stays <= 20 SQL queries and uses batch embeddings
        with (
            override_settings(
                MEILI_ENABLED=True,
                SEMANTIC_SEARCH_ENABLED=True,
                EMBEDDING_API_URL="https://embed.local/v1/embeddings",
                EMBEDDING_DIMENSIONS=3,
            ),
            mock.patch("library.services.search.requests.get", return_value=get_ok),
            mock.patch("library.services.search.requests.post", return_value=post_ok),
            mock.patch("library.services.search.requests.patch", return_value=patch_ok),
            mock.patch("library.services.search.requests.put", return_value=put_ok),
            mock.patch("library.services.search.requests.delete", return_value=del_ok),
            mock.patch("library.services.search.hybrid.fetch_embedding") as single_rb,
            mock.patch(
                "library.services.search.hybrid.fetch_embeddings_batch",
                side_effect=lambda texts, **kw: [[0.1, 0.2, 0.3] for _ in texts],
            ) as batch_rb,
            CaptureQueriesContext(connection) as queries,
        ):
            total = rebuild_search_index_all(chunk_size=5)
        self.assertEqual(total, 15)
        self.assertLessEqual(len(queries), 20)
        self.assertEqual(batch_rb.call_count, 3)
        single_rb.assert_not_called()

        # Monkeypatched search_document_for_material is respected without passing unexpected vector= kwarg
        with (
            override_settings(
                MEILI_ENABLED=True,
                SEMANTIC_SEARCH_ENABLED=True,
                EMBEDDING_API_URL="https://embed.local/v1/embeddings",
            ),
            mock.patch("library.services.search.requests.get", return_value=get_ok),
            mock.patch("library.services.search.requests.post", return_value=post_ok),
            mock.patch("library.services.search.requests.put", return_value=put_ok),
            mock.patch(
                "library.services.search.meili.search_document_for_material",
                side_effect=lambda mat, version=None: {"id": mat.pk, "title": "custom"},
            ) as custom_doc_mock,
            mock.patch("library.services.search.hybrid.fetch_embeddings_batch") as skipped_batch,
        ):
            index_materials(mats[:2], chunk_size=2)
            index_versions(vers[:2], chunk_size=2)
        self.assertEqual(custom_doc_mock.call_count, 4)
        skipped_batch.assert_not_called()
        self.assertIsNotNone(meili_search._UNSET)
        self.assertIsNotNone(hybrid_search._ORIG_FETCH_EMBEDDING)
        self.assertIsNotNone(passage_search._build_clause_tsqueries)
