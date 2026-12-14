import re
import tempfile
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import TestCase, override_settings

from library.models import (
    ArchiveGroup,
    Folder,
    GroupMembership,
    Material,
    MaterialCategory,
    MaterialTextChunk,
    MaterialVersion,
    PublicationMetadata,
)
from library.services import uploads as uploads_service
from library.services.search import (
    _apply_chunk_query_filters,
    _build_chunk_tsquery,
    build_effective_synonym_map,
    build_embedding_text_for_material,
    chunk_search_tokens,
    iter_text_chunks,
    search_document_for_material,
    search_passages_page,
    sync_version_text_chunks,
    update_index_settings,
)

User = get_user_model()

_TSQUERY_LEXEME_RE = re.compile(r"'([^']+)'(:\*)?")


def _pg_simple_tokens(text: str) -> set[str]:
    """Approximate PostgreSQL to_tsvector('simple', ...) lexemes for dual-path contract checks."""
    return set(re.findall(r"[a-z0-9]+(?:-[a-z0-9]+)*|[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+", (text or "").lower()))


def _eval_tsquery_against_search_tokens(tsquery_expr: str, search_tokens: str) -> bool:
    """Evaluate a simple `|` / `&` tsquery expression against PG-style lexemes from search_tokens."""
    lexemes = _pg_simple_tokens(search_tokens)
    for or_branch in tsquery_expr.split(" | "):
        branch = or_branch.strip()
        if branch.startswith("(") and branch.endswith(")"):
            branch = branch[1:-1]
        parts = [part.strip() for part in branch.split(" & ") if part.strip()]
        if not parts:
            continue
        matched_all = True
        for part in parts:
            match = _TSQUERY_LEXEME_RE.fullmatch(part)
            if match is None:
                matched_all = False
                break
            lex, is_prefix = match.group(1), bool(match.group(2))
            if is_prefix:
                if not any(tok.startswith(lex) for tok in lexemes):
                    matched_all = False
                    break
            elif lex not in lexemes:
                matched_all = False
                break
        if matched_all:
            return True
    return False


class SearchPrecisionTests(TestCase):
    def setUp(self):
        cache.clear()
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self._override = override_settings(MEDIA_ROOT=self._tmpdir.name, MEILI_ENABLED=False)
        self._override.enable()
        self.addCleanup(self._override.disable)

        self.user = User.objects.create_user(username="sp_researcher", password="StrongPass!2026")
        self.group = ArchiveGroup.objects.create(
            name="Precision Search Lab",
            publication_author_rules={
                "member_aliases": {
                    "Chaoda Peng": ["彭超达", "C. Peng"],
                    "Alice Chen": ["A. Chen", "陈爱丽丝"],
                }
            },
        )
        GroupMembership.objects.create(user=self.user, group=self.group, role=GroupMembership.Role.MANAGER)
        self.folder = Folder.objects.create(group=self.group, name="Papers", created_by=self.user)
        self.cat = MaterialCategory.objects.create(name="Papers", sort_order=1)

    def _create_chunked_material(self, *, title: str, text: str) -> Material:
        mat = Material.objects.create(
            title=title,
            folder=self.folder,
            category=self.cat,
            uploaded_by=self.user,
        )
        mat.groups.add(self.group)
        ver = uploads_service.create_version(
            material=mat,
            uploaded_file=SimpleUploadedFile(f"{title}.txt", text.encode("utf-8"), content_type="text/plain"),
            user=self.user,
            version_number=1,
        )
        ver.extracted_text = text
        ver.status = MaterialVersion.Status.READY
        ver.save(update_fields=["extracted_text", "status"])
        mat.current_version = ver
        mat.save(update_fields=["current_version"])
        sync_version_text_chunks(ver)
        return mat

    def test_passages_dual_path_tokenization_consistency_contract(self):
        # Single-char CJK and single-char ASCII boundary
        self.assertEqual(_build_chunk_tsquery(["光"]), "'光'")
        self.assertIsNone(_build_chunk_tsquery(["a"]))
        self.assertIn("区", chunk_search_tokens("1区"))
        self.assertIn("1", chunk_search_tokens("1区"))
        self.assertIn("区", chunk_search_tokens("1区期刊"))
        self.assertIn("区期", chunk_search_tokens("1区期刊"))
        self.assertIn("期刊", chunk_search_tokens("1区期刊"))
        self.assertIn("第", chunk_search_tokens("第3章"))
        self.assertIn("3", chunk_search_tokens("第3章"))
        self.assertIn("章", chunk_search_tokens("第3章"))
        self.assertIn("章", chunk_search_tokens("参见第3章内容"))

        # Hyphenated compounds & symbol tokens retained in both chunk_search_tokens and _build_chunk_tsquery
        for term in ("1区", "1区期刊", "U-Net", "Q-learning", "R-CNN", "ResNet-50", "A*", "C++", "C#"):
            indexed = chunk_search_tokens(f"Benchmark {term} study")
            tsq = _build_chunk_tsquery([term])
            self.assertIsNotNone(tsq, f"_build_chunk_tsquery returned None for {term!r}")
            self.assertTrue(
                _eval_tsquery_against_search_tokens(tsq, indexed),
                f"PG tsquery {tsq!r} failed against indexed tokens {indexed!r} for {term!r}",
            )

        # Positive & negative corpus to verify PG tsquery expression and SQLite fallback match identically
        corpus = {
            "1区": (
                "该期刊属于中科院1区 Top 刊物。",
                "该期刊属于中科院2区普通刊物。",
            ),
            "1区期刊": (
                "该论文发表在中科院1区期刊上。",
                "该论文发表在中科院2区期刊上。",
            ),
            "U-Net": (
                "We propose a modified U-Net backbone for medical segmentation.",
                "We propose a deep neural network for classification.",
            ),
            "Q-learning": (
                "Multi-agent Q-learning improves path convergence.",
                "Deep supervised learning improves accuracy.",
            ),
            "A*": (
                "The A* heuristic search guarantees optimal grid paths.",
                "A standard greedy search heuristic was tested.",
            ),
            "C++": (
                "The core solver is implemented in modern C++ for low latency.",
                "The core solver is implemented in C and Fortran.",
            ),
        }

        created_docs: dict[str, tuple[Material, Material]] = {}
        for idx, (query, (pos_text, neg_text)) in enumerate(corpus.items()):
            pos_mat = self._create_chunked_material(title=f"pos_{idx}", text=pos_text)
            neg_mat = self._create_chunked_material(title=f"neg_{idx}", text=neg_text)
            created_docs[query] = (pos_mat, neg_mat)

        for query, (pos_mat, neg_mat) in created_docs.items():
            # 1. SQLite fallback path execution
            sqlite_res = search_passages_page(query, self.user, limit=20, offset=0)
            sqlite_ids = {item["material_id"] for item in sqlite_res["items"]}
            self.assertIn(pos_mat.pk, sqlite_ids, f"SQLite missed positive doc for {query!r}")
            self.assertNotIn(neg_mat.pk, sqlite_ids, f"SQLite false-matched negative doc for {query!r}")

            # 2. PostgreSQL tsquery expression & _apply_chunk_query_filters RawSQL consistency
            tsq = _build_chunk_tsquery([query])
            self.assertIsNotNone(tsq)
            pos_tokens = MaterialTextChunk.objects.get(version=pos_mat.current_version).search_tokens
            neg_tokens = MaterialTextChunk.objects.get(version=neg_mat.current_version).search_tokens
            self.assertTrue(
                _eval_tsquery_against_search_tokens(tsq, pos_tokens),
                f"PG tsquery {tsq!r} missed positive tokens {pos_tokens!r} for {query!r}",
            )
            self.assertFalse(
                _eval_tsquery_against_search_tokens(tsq, neg_tokens),
                f"PG tsquery {tsq!r} false-matched negative tokens {neg_tokens!r} for {query!r}",
            )

            with mock.patch.object(connection, "vendor", "postgresql"):
                pg_qs = _apply_chunk_query_filters(MaterialTextChunk.objects.all(), [[query]])
                self.assertIn("to_tsvector('simple', search_tokens) @@ to_tsquery('simple',", str(pg_qs.query))

        # Verify 1-char CJK query ("1区") matches unspaced multi-char CJK run ("1区期刊") identically on both paths
        pos_unspaced, neg_unspaced = created_docs["1区期刊"]
        sqlite_unspaced_ids = {
            item["material_id"] for item in search_passages_page("1区", self.user, limit=20)["items"]
        }
        self.assertIn(pos_unspaced.pk, sqlite_unspaced_ids)
        self.assertNotIn(neg_unspaced.pk, sqlite_unspaced_ids)
        tsq_1qu = _build_chunk_tsquery(["1区"])
        self.assertTrue(
            _eval_tsquery_against_search_tokens(
                tsq_1qu, MaterialTextChunk.objects.get(version=pos_unspaced.current_version).search_tokens
            )
        )
        self.assertFalse(
            _eval_tsquery_against_search_tokens(
                tsq_1qu, MaterialTextChunk.objects.get(version=neg_unspaced.current_version).search_tokens
            )
        )

        # benchmark_scale.py chunk_search_tokens + iter_text_chunks compatibility
        sample_chunks = list(iter_text_chunks("ResNet-50 and U-Net in 1区 C++ A*"))
        self.assertEqual(len(sample_chunks), 1)
        self.assertTrue(chunk_search_tokens(sample_chunks[0][1]))

    def test_meili_settings_synonyms_and_group_member_aliases(self):
        mock_patch_resp = mock.MagicMock(status_code=202)
        mock_patch_resp.json.return_value = {"taskUid": 11}
        mock_patch_resp.raise_for_status.return_value = None
        with (
            override_settings(MEILI_ENABLED=True, MEILI_URL="http://meili.local:7700"),
            mock.patch("library.services.search.meili.requests.patch", return_value=mock_patch_resp) as patch_mock,
        ):
            update_index_settings()

        payload = patch_mock.call_args.kwargs["json"]
        self.assertEqual(payload["typoTolerance"], {"disableOnNumbers": True})
        self.assertEqual(payload["nonSeparatorTokens"], ["*", "+", "#", "-"])
        locales = payload["localizedAttributes"][0]["locales"]
        self.assertIn("cmn", locales)
        self.assertIn("eng", locales)

        syn_map = build_effective_synonym_map()
        for src, expected_peer in (
            ("无人机", "uav"),
            ("uav", "unmanned aerial vehicle"),
            ("路径规划", "path planning"),
            ("多目标优化", "multi-objective optimization"),
            ("进化计算", "evolutionary computation"),
            ("强化学习", "rl"),
            ("大语言模型", "llm"),
        ):
            peers_cf = {p.casefold() for p in syn_map.get(src, [])}
            self.assertIn(expected_peer.casefold(), peers_cf, f"Missing synonym {expected_peer!r} for {src!r}")

        # Group publication merges matching member_aliases without leaking unrelated members
        pub_mat = Material.objects.create(
            title="Constraint Handling via Evolutionary Computation",
            record_type=Material.RecordType.PUBLICATION,
            folder=self.folder,
            uploaded_by=self.user,
        )
        pub_mat.groups.add(self.group)
        PublicationMetadata.objects.create(
            material=pub_mat,
            authors="Peng, Chaoda and Goodman, Erik D.",
            journal_name="IEEE Transactions on Evolutionary Computation",
            publication_year=2025,
        )
        doc = search_document_for_material(pub_mat, vector=None)
        self.assertIn("彭超达", doc["authors_search"])
        self.assertIn("c peng", doc["authors_search"])
        self.assertNotIn("alice chen", doc["authors_search"])
        self.assertNotIn("陈爱丽丝", doc["authors_search"])

    def test_group_member_aliases_do_not_collide_on_shared_initials(self):
        shared_init_group = ArchiveGroup.objects.create(
            name="Shared Initials Lab",
            publication_author_rules={
                "member_aliases": {
                    "Chao Peng": ["彭超"],
                    "Chen Peng": ["彭晨"],
                }
            },
        )
        GroupMembership.objects.create(user=self.user, group=shared_init_group, role=GroupMembership.Role.MANAGER)
        shared_folder = Folder.objects.create(group=shared_init_group, name="SharedPapers", created_by=self.user)

        mat_chao = Material.objects.create(
            title="Chao Peng Paper",
            record_type=Material.RecordType.PUBLICATION,
            folder=shared_folder,
            uploaded_by=self.user,
        )
        mat_chao.groups.add(shared_init_group)
        PublicationMetadata.objects.create(
            material=mat_chao,
            authors="Peng, Chao and Goodman, Erik D.",
            journal_name="IEEE TEVC",
            publication_year=2025,
        )

        mat_chen = Material.objects.create(
            title="Chen Peng Paper",
            record_type=Material.RecordType.PUBLICATION,
            folder=shared_folder,
            uploaded_by=self.user,
        )
        mat_chen.groups.add(shared_init_group)
        PublicationMetadata.objects.create(
            material=mat_chen,
            authors="Peng, Chen",
            journal_name="IEEE TEVC",
            publication_year=2025,
        )

        # Even when another group explicitly defines C. Peng as an alias for Chaoda Peng,
        # distinct full-name author "Peng, Chen" must not match via synthesized initial "c peng".
        mat_chen_in_self = Material.objects.create(
            title="Chen Peng in Precision Group",
            record_type=Material.RecordType.PUBLICATION,
            folder=self.folder,
            uploaded_by=self.user,
        )
        mat_chen_in_self.groups.add(self.group)
        PublicationMetadata.objects.create(
            material=mat_chen_in_self,
            authors="Peng, Chen",
            journal_name="IEEE TEVC",
            publication_year=2025,
        )

        doc_chao = search_document_for_material(mat_chao, vector=None)
        self.assertIn("彭超", doc_chao["authors_search"])
        self.assertNotIn("彭晨", doc_chao["authors_search"])

        doc_chen = search_document_for_material(mat_chen, vector=None)
        self.assertIn("彭晨", doc_chen["authors_search"])
        self.assertNotIn("彭超", doc_chen["authors_search"])

        doc_chen_in_self = search_document_for_material(mat_chen_in_self, vector=None)
        self.assertNotIn("彭超达", doc_chen_in_self["authors_search"])

    def test_build_embedding_text_for_material_short_and_long_sampling(self):
        pub_short = Material.objects.create(
            title="Short Paper",
            tags="uav, planning",
            description="Concise abstract for UAV path planning.",
            record_type=Material.RecordType.PUBLICATION,
            folder=self.folder,
            uploaded_by=self.user,
        )
        PublicationMetadata.objects.create(
            material=pub_short,
            authors="Peng, Chaoda",
            journal_name="TEVC",
            publication_year=2025,
        )
        ver_short = MaterialVersion.objects.create(
            material=pub_short,
            version_number=1,
            original_name="short.pdf",
            extension=".pdf",
            extracted_text="Introduction and conclusion fit completely.",
            file_size=64,
            sha256="a" * 64,
            created_by=self.user,
        )
        short_out = build_embedding_text_for_material(pub_short, ver_short)
        self.assertEqual(
            short_out,
            "Short Paper\nuav, planning\nConcise abstract for UAV path planning.\nPeng, Chaoda\nTEVC\nIntroduction and conclusion fit completely.",
        )

        # Long paper (> 30k chars): captures header + head + middle + tail within <= 6000 chars
        long_body = (
            "HEAD_INTRO_MARKER "
            + ("background context sentence. " * 450)
            + " MIDDLE_METHOD_MARKER "
            + ("experimental ablation detail. " * 450)
            + " TAIL_CONCLUSION_MARKER final experimental results and conclusion."
        )
        ver_long = MaterialVersion.objects.create(
            material=pub_short,
            version_number=2,
            original_name="long.pdf",
            extension=".pdf",
            extracted_text=long_body,
            file_size=len(long_body),
            sha256="b" * 64,
            created_by=self.user,
        )
        long_out = build_embedding_text_for_material(pub_short, ver_long)
        self.assertLessEqual(len(long_out), 6000)
        self.assertIn("Short Paper", long_out)
        self.assertIn("Concise abstract for UAV path planning.", long_out)
        self.assertIn("HEAD_INTRO_MARKER", long_out)
        self.assertIn("MIDDLE_METHOD_MARKER", long_out)
        self.assertIn("TAIL_CONCLUSION_MARKER", long_out)
