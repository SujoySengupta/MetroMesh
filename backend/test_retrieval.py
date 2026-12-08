import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile

import db
import ingest
import main


class HybridRetrievalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "retrieval.db"
        db.init_db(self.db_path)
        self.conn = db.get_connection(self.db_path)
        self.embedding = [0.1] * db.EMBEDDING_DIM
        self.notebook_id = db.create_notebook(self.conn, "Primary")["id"]
        self.other_notebook_id = db.create_notebook(self.conn, "Other")["id"]

        self.active_source_ids: set[str] = set()
        self.boundary_chunk_ids: set[str] = set()
        self.contact_chunk_id = self._add_source(
            self.notebook_id,
            "Profile.pdf",
            [
                "Profile introduction.",
                "Jane Doe contact: jane@example.com, phone +1 (415) 555-2671.",
                "Closing notes.",
            ],
        )[1][1]
        self.keyword_chunk_id = self._add_source(
            self.notebook_id,
            "Project.pdf",
            [
                "Project overview.",
                "The unique ZephyrMarker identifies the deployment.",
                "Project conclusion.",
            ],
        )[1][1]
        self.phone_chunk_id = self._add_source(
            self.notebook_id,
            "Phone.pdf",
            [
                "Phone record header.",
                "4155550101",
                "Phone record footer.",
            ],
        )[1][1]
        self._add_source(
            self.notebook_id,
            "Inactive.pdf",
            ["Contact inactive@example.com, phone 9876543210."],
            is_active=False,
        )
        self._add_source(
            self.other_notebook_id,
            "OtherNotebook.pdf",
            ["Contact outside@example.com, phone 9876543210."],
        )
        self.conn.commit()

    def tearDown(self) -> None:
        self.conn.close()
        self.temp_dir.cleanup()

    def _add_source(
        self,
        notebook_id: str,
        title: str,
        chunks: list[str],
        is_active: bool = True,
    ) -> tuple[str, list[str]]:
        source_id = db.create_source(
            self.conn,
            notebook_id,
            title,
            "text",
        )["id"]
        self.conn.execute(
            "UPDATE sources SET status = 'READY', is_active = ? WHERE id = ?",
            (int(is_active), source_id),
        )

        chunk_ids = []
        for index, content in enumerate(chunks):
            chunk_id = db.insert_chunk_with_embedding(
                self.conn,
                notebook_id,
                source_id,
                index,
                content,
                f"Section {index + 1}",
                self.embedding,
            )
            chunk_ids.append(chunk_id)

        if is_active and notebook_id == self.notebook_id:
            self.active_source_ids.add(source_id)
            self.boundary_chunk_ids.update((chunk_ids[0], chunk_ids[-1]))

        return source_id, chunk_ids

    def test_contact_and_boundary_retrieval_is_scoped_to_active_notebook_sources(self) -> None:
        chunks = main.retrieve_hybrid_context(
            self.conn,
            self.notebook_id,
            "Give me Jane's contact details and email",
            self.embedding,
            top_k=1,
        )
        retrieved_ids = {chunk["chunk_id"] for chunk in chunks}

        self.assertIn(self.contact_chunk_id, retrieved_ids)
        self.assertIn(self.phone_chunk_id, retrieved_ids)
        self.assertTrue(self.boundary_chunk_ids.issubset(retrieved_ids))
        self.assertTrue(
            {chunk["source_id"] for chunk in chunks}.issubset(self.active_source_ids)
        )
        self.assertEqual(len(chunks), len(retrieved_ids))

    def test_keyword_retrieval_finds_a_non_boundary_chunk(self) -> None:
        chunks = main.retrieve_hybrid_context(
            self.conn,
            self.notebook_id,
            "Find ZephyrMarker",
            self.embedding,
            top_k=1,
        )

        self.assertIn(self.keyword_chunk_id, {chunk["chunk_id"] for chunk in chunks})

    def test_exact_name_keywords_precede_crowded_boundary_and_vector_hits(self) -> None:
        _, target_chunk_ids = self._add_source(
            self.notebook_id,
            "SamplePerson.pdf",
            [
                "Profile cover page.",
                "Contact for SAMPLE PERSON is listed here.",
                "Profile closing page.",
            ],
        )
        for index in range(9):
            self._add_source(
                self.notebook_id,
                f"Filler-{index}.pdf",
                [
                    f"Filler {index} cover.",
                    f"Unrelated body text {index}.",
                    f"Filler {index} closing.",
                ],
            )

        chunks = main.retrieve_hybrid_context(
            self.conn,
            self.notebook_id,
            "Who has the contact details for Sample Person?",
            self.embedding,
            top_k=10,
        )
        chunk_ids = [chunk["chunk_id"] for chunk in chunks]

        target_index = chunk_ids.index(target_chunk_ids[1])
        self.assertLess(target_index, 14)
        self.assertEqual(chunks[target_index - 1]["source_title"], "SamplePerson.pdf")
        self.assertEqual(chunks[target_index - 1]["chunk_index"], 0)

    def test_keyword_search_escapes_like_wildcards_and_ignores_case(self) -> None:
        _, chunk_ids = self._add_source(
            self.notebook_id,
            "Identifier.pdf",
            ["Header.", "The exact token NameTag_Alpha appears here.", "Footer."],
        )
        matching = db.search_keyword_chunks(
            self.conn,
            self.notebook_id,
            ["NAMETAG_ALPHA"],
        )
        wildcard_only = db.search_keyword_chunks(
            self.conn,
            self.notebook_id,
            ["NAMETAGXALPHA"],
        )

        self.assertIn(chunk_ids[1], {chunk["chunk_id"] for chunk in matching})
        self.assertNotIn(chunk_ids[1], {chunk["chunk_id"] for chunk in wildcard_only})

    def test_system_prompt_requires_grounded_contact_extraction_and_citations(self) -> None:
        messages = main._build_grounded_messages(
            "What is the contact information?",
            [],
            [],
            [],
        )
        system_message = messages[0]["content"]
        user_message = messages[1]["content"]

        self.assertIn("You are MetroMesh", system_message)
        self.assertIn("ALWAYS inspect the provided [Context] excerpts", system_message)
        self.assertIn("phone numbers, email addresses", system_message)
        self.assertIn("[DocumentName.docx]", system_message)
        self.assertIn("documents the user uploaded to this workspace", user_message)
        self.assertIn("Do not claim you cannot access files", user_message)

    def test_contact_fallback_does_not_add_contacts_to_unrelated_queries(self) -> None:
        answer = main.finalize_contact_answer(
            "Summarize this document",
            "It is a profile.",
            [
                {
                    "source_title": "Profile.docx",
                    "content": "jane@example.com, 4155552671",
                }
            ],
        )

        self.assertEqual(answer, "It is a profile.")

    def test_contact_fallback_omits_bibliography_urls_and_formats_contacts(self) -> None:
        chunks = [
            {
                "source_title": "Profile.docx",
                "content": (
                    "Jane Doe, jane @ example.com, +91 9876543210, "
                    "+1 (415) 555-2671. References: "
                    "https://example.com/paper-a https://example.com/paper-b"
                ),
            }
        ]

        answer = main.finalize_contact_answer(
            "What is the contact info in this file?",
            "I cannot provide personal contact information.",
            chunks,
        )

        self.assertNotIn("cannot", answer.lower())
        self.assertIn("jane@example.com [Profile.docx]", answer)
        self.assertIn("+91 9876543210 [Profile.docx]", answer)
        self.assertNotIn("https://", answer)
        self.assertNotIn("415", answer)

    def test_docx_extraction_includes_headers_footers_and_hyperlink_targets(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            docx_path = Path(temp_dir) / "contact.docx"
            document_xml = b"""\
                <w:document
                    xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"
                    xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"
                    xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">
                  <w:body>
                    <w:p>
                      <w:hyperlink r:id="rId1">
                        <w:r><w:t>LinkedIn</w:t></w:r>
                      </w:hyperlink>
                    </w:p>
                    <a:p><a:r><a:t>Shape contact text</a:t></a:r></a:p>
                  </w:body>
                </w:document>
                """
            relationships_xml = b"""\
                <Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
                  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink"
                    Target="https://www.linkedin.com/in/jane-doe" TargetMode="External" />
                  <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink"
                    Target="mailto:jane%40example.com" TargetMode="External" />
                </Relationships>
                """
            footnotes_relationships_xml = b"""\
                <Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
                  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink"
                    Target="tel:%2B14155552671" TargetMode="External" />
                </Relationships>
                """
            header_xml = b"""\
                <w:hdr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
                  <w:p><w:r><w:t>jane@example.com</w:t></w:r></w:p>
                </w:hdr>
                """
            footer_xml = b"""\
                <w:ftr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
                  <w:p><w:r><w:t>4155552671</w:t></w:r></w:p>
                </w:ftr>
                """
            footnotes_xml = b"""\
                <w:footnotes xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
                  <w:footnote><w:p><w:r><w:t>Footnote contact text</w:t></w:r></w:p></w:footnote>
                </w:footnotes>
                """
            endnotes_xml = b"""\
                <w:endnotes xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
                  <w:endnote><w:p><w:r><w:t>Endnote contact text</w:t></w:r></w:p></w:endnote>
                </w:endnotes>
                """
            with ZipFile(docx_path, "w") as archive:
                archive.writestr("word/document.xml", document_xml)
                archive.writestr("word/_rels/document.xml.rels", relationships_xml)
                archive.writestr("word/header1.xml", header_xml)
                archive.writestr("word/footer1.xml", footer_xml)
                archive.writestr(
                    "word/footnotes.xml",
                    footnotes_xml,
                )
                archive.writestr(
                    "word/_rels/footnotes.xml.rels",
                    footnotes_relationships_xml,
                )
                archive.writestr("word/endnotes.xml", endnotes_xml)

            extracted = ingest.extract_docx_text(docx_path)

        self.assertIn("jane@example.com", extracted)
        self.assertIn("4155552671", extracted)
        self.assertIn("LinkedIn", extracted)
        self.assertIn("https://www.linkedin.com/in/jane-doe", extracted)
        self.assertIn("Shape contact text", extracted)
        self.assertIn("Footnote contact text", extracted)
        self.assertIn("Endnote contact text", extracted)
        self.assertIn("Email: jane@example.com", extracted)
        self.assertIn("Phone: +14155552671", extracted)


class SourceSupersessionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "supersession.db"
        db.init_db(self.db_path)
        self.conn = db.get_connection(self.db_path)
        self.notebook_id = db.create_notebook(self.conn, "Supersession test")["id"]

    def tearDown(self) -> None:
        self.conn.close()
        self.temp_dir.cleanup()

    def _create_source(self, title: str, created_at: str, status: str) -> str:
        source_id = db.create_source(
            self.conn,
            self.notebook_id,
            title,
            "text",
        )["id"]
        self.conn.execute(
            "UPDATE sources SET created_at = ?, status = ? WHERE id = ?",
            (created_at, status, source_id),
        )
        return source_id

    def _add_embedding(self, source_id: str, embedding: list[float]) -> None:
        db.insert_chunk_with_embedding(
            conn=self.conn,
            notebook_id=self.notebook_id,
            source_id=source_id,
            chunk_index=0,
            content="test content",
            location_label="Section 1",
            embedding=embedding,
        )

    def test_supersedes_matching_names_and_semantically_similar_sources(self) -> None:
        orthogonal = [0.0, 1.0] + [0.0] * (db.EMBEDDING_DIM - 2)
        updated_embedding = [1.0, 0.0] + [0.0] * (db.EMBEDDING_DIM - 2)
        semantic_embedding = [0.73, (1.0 - 0.73**2) ** 0.5] + [0.0] * (
            db.EMBEDDING_DIM - 2
        )

        matching_name_id = self._create_source(
            "Spec_v1.pdf",
            "2025-01-01T00:00:00+00:00",
            "READY",
        )
        semantic_match_id = self._create_source(
            "Related.pdf",
            "2025-01-02T00:00:00+00:00",
            "READY",
        )
        unrelated_id = self._create_source(
            "Unrelated.pdf",
            "2025-01-03T00:00:00+00:00",
            "READY",
        )
        new_source_id = self._create_source(
            "Spec_v2.pdf",
            "2025-01-04T00:00:00+00:00",
            "PROCESSING",
        )
        self._add_embedding(matching_name_id, orthogonal)
        self._add_embedding(semantic_match_id, semantic_embedding)
        self._add_embedding(unrelated_id, orthogonal)

        superseded_ids = ingest._supersede_matching_sources(
            self.conn,
            self.notebook_id,
            new_source_id,
            "Spec_v2.pdf",
            [updated_embedding],
        )

        self.assertCountEqual(
            superseded_ids,
            [matching_name_id, semantic_match_id],
        )
        statuses = {
            row["id"]: row["status"]
            for row in self.conn.execute(
                "SELECT id, status FROM sources WHERE id IN (?, ?, ?)",
                (matching_name_id, semantic_match_id, unrelated_id),
            )
        }
        self.assertEqual(statuses[matching_name_id], "SUPERSEDED")
        self.assertEqual(statuses[semantic_match_id], "SUPERSEDED")
        self.assertEqual(statuses[unrelated_id], "READY")

    def test_source_badge_preserves_superseded_source_status(self) -> None:
        self.assertEqual(
            main._compute_source_badge("superseded", 0, 0, 0, 0),
            "SUPERSEDED",
        )


if __name__ == "__main__":
    unittest.main()
