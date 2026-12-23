from __future__ import annotations

import base64
from io import BytesIO
import json
from pathlib import Path
import shutil
import tempfile
import threading
import unittest
from urllib.request import Request, urlopen
from urllib.error import HTTPError
import zipfile

from texproof.diffing import compare_documents, diff_tokens
from texproof.document import parse_document, tokenize_tex
from texproof.review import _pdf_content_rect, build_review
from texproof.server import make_server
from texproof import edits as edit_service
from texproof.store import Store, StoreError, compute_snapshot_digest, detect_main_file, validate_rel_path

ROOT = Path(__file__).resolve().parents[2]
SAMPLE = ROOT / "texproof" / "demo"
ORIGINAL = SAMPLE / "original" / "main.tex"
REVISED = SAMPLE / "revised" / "main.tex"


def sample_docs():
    return (
        parse_document(ORIGINAL.read_text(encoding="utf-8")),
        parse_document(REVISED.read_text(encoding="utf-8")),
    )


def tex(body: str, title: str = "A Tiny Paper") -> str:
    return (
        "\\documentclass{article}\n"
        f"\\title{{{title}}}\n"
        "\\begin{document}\n\\maketitle\n"
        + body
        + "\n\\end{document}\n"
    )


def upload_files(files: dict[str, bytes]) -> list[dict[str, str]]:
    return [{"path": p, "data": base64.b64encode(d).decode("ascii")} for p, d in files.items()]


class DocumentParsingTests(unittest.TestCase):
    def test_sample_structure_and_metadata(self):
        doc, new = sample_docs()
        self.assertEqual(doc.macros["method"], "Aurora")
        self.assertEqual(doc.macro_defs["method"], {"arity": 0, "body": "Aurora"})
        self.assertEqual(doc.labels["sec:method"]["number"], "2")
        self.assertEqual(doc.labels["sec:checklist"]["number"], "A")
        self.assertEqual(new.labels["sec:checklist"]["number"], "A")
        self.assertIn("A.1", [b.number for b in new.blocks if b.kind == "heading"])

    def test_paragraphs_lists_keywords_and_equations(self):
        doc, _ = sample_docs()
        items = [b for b in doc.blocks if b.kind == "list"]
        self.assertEqual(len(items), 2)
        self.assertEqual(len(items[0].items), 3)
        self.assertIn("compact note template", items[0].items[0]["raw"])
        equation = next(b for b in doc.blocks if b.label == "eq:score")
        self.assertIn("\\alpha Q", equation.formula or "")
        self.assertNotIn("\\label", equation.formula or "")
        paragraph = next(b for b in doc.blocks if b.kind == "paragraph" and b.line == 22)
        self.assertIn("Introduction", paragraph.section)

    def test_comment_only_changes_do_not_change_blocks(self):
        base = tex("\\section{One}\nReal text stays.\n% old comment\n")
        changed_comments = tex("\\section{One}\nReal text stays.\n% a completely different comment\n")
        a, b = parse_document(base), parse_document(changed_comments)
        result = compare_documents(a, b)
        self.assertEqual(result["stats"]["changes"], 0)

    def test_block_insert_delete_and_rewrite(self):
        a = parse_document(tex("\\section{One}\nThat is a small test with ten words in total.\n\nZebras gallop across the savannah every morning.\n"))
        b = parse_document(tex("\\section{One}\nThat is a much clearer test with ten words in total.\n\nQuantum circuits use superposition and interference.\n\nAnother new paragraph arrives.\n"))
        r = compare_documents(a, b)
        self.assertEqual(r["stats"]["changes"], 4)
        self.assertEqual(r["stats"]["by_type"].get("added"), 2)
        self.assertGreater(r["stats"]["by_type"].get("removed", 0), 0)
        changed = next(b for b in r["blocks"] if b["status"] == "modified")
        self.assertTrue(any(seg["op"] == "insert" for seg in changed["segments"]))
        self.assertTrue(any(seg["op"] == "delete" for seg in changed["segments"]))

    def test_word_level_diff_keeps_latex_atomic(self):
        old = r"Use \method{} on $f=30\%$ as in \cite{alpha,beta} and Figure~\ref{fig:x}."
        new = r"Use \method{} with $f=40\%$ as in \cite{alpha,beta} and Figure~\ref{fig:x}."
        a = tokenize_tex(old)
        b = tokenize_tex(new)
        maths = [t for t in a if t["k"] == "m"]
        self.assertEqual(len(maths), 1)
        self.assertEqual(maths[0]["v"], r"f=30\%")
        cite = next(t for t in a if t["k"] == "cite")
        self.assertEqual(cite["v"], "alpha,beta")
        ref = next(t for t in a if t["k"] == "ref")
        self.assertEqual((ref["v"], ref["c"]), ("fig:x", "ref"))
        cmd = next(t for t in a if t["k"] == "cmd")
        self.assertEqual(cmd["v"], r"\method{}")
        segs, ins, dele = diff_tokens(a, b)
        self.assertGreater(ins, 0)
        self.assertGreater(dele, 0)
        all_text = "".join(t["v"] for seg in segs for t in seg["tokens"])
        for atomic in (r"\method{}", "alpha,beta", "fig:x"):
            self.assertIn(atomic, all_text)

    def test_whitespace_and_equivalent_escapes_are_not_edits(self):
        a = parse_document(tex("Alpha   beta.\n"))
        b = parse_document(tex("Alpha beta.\n"))
        self.assertEqual(compare_documents(a, b)["stats"]["changes"], 0)
        ta = tokenize_tex(r"50\% of them")
        tb = tokenize_tex("50% of them")
        self.assertEqual([(t["k"], t["v"]) for t in ta], [(t["k"], t["v"]) for t in tb])


class SampleComparisonTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.old, cls.new = sample_docs()
        cls.result = compare_documents(cls.old, cls.new)

    def test_sample_change_summary(self):
        stats = self.result["stats"]
        self.assertEqual(stats["changes"], 13)
        self.assertEqual(
            stats["by_type"],
            {"modified": 8, "removed": 2, "moved": 2, "added": 1},
        )
        self.assertEqual(stats["inserted"], 24)
        self.assertEqual(stats["deleted"], 32)
        self.assertEqual(len(self.result["changes"]), 13)
        self.assertEqual([c["seq"] for c in self.result["changes"]], list(range(1, 14)))

    def test_moves_are_detected_not_just_deleted_and_added(self):
        by_type = {}
        for c in self.result["changes"]:
            by_type.setdefault(c["type"], []).append(c)
        moved = by_type["moved"]
        self.assertEqual(len(moved), 2)
        self.assertTrue(all(c["kind"] == "paragraph" for c in moved))
        moved_par = next(c for c in moved if c["to_line"] == 104)
        self.assertEqual(moved_par["from_line"], 47)
        self.assertTrue(moved_par["origin_uid"])
        dest = next(b for b in self.result["blocks"] if b["uid"] == moved_par["target_uid"])
        self.assertEqual(dest["status"], "moved")
        origin = next(b for b in self.result["blocks"] if b["uid"] == moved_par["origin_uid"])
        self.assertTrue(origin["is_origin"])
        self.assertEqual(origin["status"], "move_origin")
        self.assertEqual(origin["change_seq"], moved_par["seq"])

    def test_caption_has_inline_diff_and_source_diff(self):
        table = next(b for b in self.result["blocks"] if b["kind"] == "table" and b["status"] == "modified")
        self.assertTrue(table["caption_changed"])
        self.assertTrue(table["caption_segments"])
        caption = "".join(t["v"] for s in table["caption_segments"] for t in s["tokens"])
        self.assertIn("open issues", caption)
        self.assertTrue(table["source_changed"])
        self.assertTrue(table["source_diff"])
        self.assertTrue(any(row["op"] == "insert" and "Open issue" in row["text"] for row in table["source_diff"]))

    def test_reference_and_citation_maps(self):
        self.assertEqual(self.old.labels["sec:method"]["number"], "2")
        self.assertEqual(self.new.labels["sec:checklist"]["number"], "A")
        self.assertEqual(len(self.result["outline"]), 9)
        method = next(o for o in self.result["outline"] if o["number"] == "2")
        self.assertEqual(method["title"], "Method")


class PdfPreviewCropTests(unittest.TestCase):
    def test_pdf_figure_preview_crops_blank_page_margins(self):
        try:
            import fitz
        except Exception:
            self.skipTest("需要 PyMuPDF")
        with tempfile.TemporaryDirectory(prefix="texproof-crop-") as td:
            path = Path(td) / "wide-margin.pdf"
            doc = fitz.open()
            page = doc.new_page(width=300, height=200)
            page.draw_rect(fitz.Rect(100, 50, 200, 100), color=(1, 0, 0), fill=(1, 0, 0))
            doc.save(str(path))
            doc.close()
            doc = fitz.open(str(path))
            try:
                rect = _pdf_content_rect(doc[0])
                self.assertLess(rect.width, 140)
                self.assertLess(rect.height, 80)
                self.assertGreater(rect.x0, 85)
                self.assertLess(rect.width / rect.height, 2.2)
            finally:
                doc.close()


class StorageAndApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="texproof-test-"))
        self.store = Store(self.tmp / "data", None)
        self.base_files = {
            "main.tex": tex("\\section{Intro}\nHello old world.\n\nA second paragraph remains stable.\n").encode(),
            "fig.png": b"not-a-real-png-but-an-asset-v1",
            "refs.bib": b"@article{a, title={A}}",
        }
        self.project = self.store.create_project("Tiny Test", self.base_files)
        self.pid = self.project["id"]
        self.r0 = self.project["rounds"][0]["id"]

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_creation_revision_cumulative_and_assets(self):
        rev = self.store.add_revision(
            self.pid,
            {"main.tex": tex("\\section{Intro}\nHello bright new world.\n\nA second paragraph remains stable.\n").encode(), "fig.png": b"new asset bytes"},
            label="第一轮",
            note="测试",
        )
        self.assertEqual(len(rev["rounds"]), 2)
        rid = rev["rounds"][1]["id"]
        review = build_review(self.store, self.pid, rid, "previous")
        self.assertEqual(review["stats"]["changes"], 1)
        self.assertEqual([a["path"] for a in review["assets"]], ["fig.png"])
        self.assertEqual(review["assets"][0]["status"], "modified")
        cumulative = build_review(self.store, self.pid, rid, "cumulative")
        self.assertEqual(cumulative["stats"]["changes"], 1)
        self.assertEqual(cumulative["from_round"]["id"], self.r0)
        self.assertEqual(review["main_file"], "main.tex")
        self.assertEqual(review["blocks"][0]["new"]["image_width"], None)
        with self.assertRaises(StoreError) as ctx:
            self.store.add_revision(
                self.pid,
                {"main.tex": tex("\\section{Intro}\nHello bright new world.\n\nA second paragraph remains stable.\n").encode(), "fig.png": b"new asset bytes"},
            )
        self.assertEqual(ctx.exception.code, "no_changes")

    def test_revision_can_overlay_only_changed_main_file(self):
        rev = self.store.add_revision(self.pid, {"main.tex": tex("\\section{Intro}\nHello old world.\n\nChanged second paragraph.\n").encode()})
        self.assertEqual(len(rev["rounds"]), 2)
        self.assertEqual(self.store.changed_assets(self.pid, self.r0, rev["rounds"][1]["id"]), [])

    def test_review_can_compare_any_earlier_selected_version(self):
        project = self.store.create_project(
            "Arbitrary Base",
            {"main.tex": tex("\\section{Intro}\nAlpha one.\n").encode("utf-8")},
        )
        pid = project["id"]
        p = project
        for line in ("Alpha one. Beta two.", "Alpha one. Beta two. Gamma three.", "Alpha one. Beta two. Gamma three. Delta four."):
            p = self.store.add_revision(pid, {"main.tex": tex("\\section{Intro}\n" + line + "\n").encode("utf-8")})
        rounds = p["rounds"]
        self.assertEqual(len(rounds), 4)
        rid0, rid1, rid2, rid3 = [r["id"] for r in rounds]
        chosen = build_review(self.store, pid, rid3, rid1)
        self.assertEqual(chosen["scope"], rid1)
        self.assertEqual(chosen["from_round"]["id"], rid1)
        self.assertEqual(chosen["to_round"]["id"], rid3)
        self.assertFalse(chosen["is_same"])
        self.assertGreater(chosen["stats"]["changes"], 0)
        self.assertEqual(build_review(self.store, pid, rid3, rid2)["from_round"]["id"], rid2)
        self.assertEqual(build_review(self.store, pid, rid3, "cumulative")["from_round"]["id"], rid0)
        with self.assertRaises(StoreError) as self_scope:
            build_review(self.store, pid, rid3, rid3)
        self.assertEqual(self_scope.exception.code, "invalid_scope")
        with self.assertRaises(StoreError) as future_scope:
            build_review(self.store, pid, rid2, rid3)
        self.assertEqual(future_scope.exception.code, "invalid_scope")
        with self.assertRaises(StoreError) as missing_scope:
            build_review(self.store, pid, rid3, "r-000000000000")
        self.assertEqual(missing_scope.exception.code, "round_not_found")

    def test_create_project_from_original_and_revised_pair_is_atomic(self):
        original = {
            "main.tex": tex("\\section{Intro}\nThe original sentence stays.\n").encode(),
            "fig.png": b"figure one",
        }
        revised = {
            "main.tex": tex("\\section{Intro}\nThe revised and improved sentence stays.\n").encode(),
        }
        store = Store(self.tmp / "pair-data", None)
        project = store.create_project_with_revision(
            "选稿对照", original, revised, label="初稿润色", note="同时选定两版"
        )
        self.assertEqual([r["label"] for r in project["rounds"]], ["原稿", "初稿润色"])
        review = build_review(store, project["id"], project["rounds"][1]["id"], "previous")
        self.assertEqual(review["stats"]["changes"], 1)
        self.assertEqual(review["from_round"]["seq"], 0)
        self.assertEqual(review["to_round"]["seq"], 1)
        # Re-uploading an identical pair must not leave an orphaned project.
        with self.assertRaises(StoreError) as ctx:
            store.create_project_with_revision("Same pair", original, original)
        self.assertEqual(ctx.exception.code, "no_changes")
        self.assertEqual(len(store.list_projects()), 1)

    def test_clone_latest_creates_editable_working_copy_and_saves_source(self):
        original_text = "\\section{Intro}\nHello old world.\n\nA second paragraph remains stable.\n"
        with self.assertRaises(StoreError) as locked:
            self.store.save_main_source(self.pid, self.r0, tex("\\section{Intro}\nChanged baseline.\n"))
        self.assertEqual(locked.exception.code, "round_readonly")
        project = self.store.clone_latest_revision(self.pid)
        self.assertEqual(len(project["rounds"]), 2)
        self.assertFalse(project["rounds"][0]["editable"])
        self.assertTrue(project["rounds"][1]["editable"])
        new_rid = project["rounds"][1]["id"]
        self.assertEqual(project["rounds"][1]["origin"], "manual_copy")
        source = self.store.get_main_source(self.pid, new_rid)
        self.assertTrue(source["editable"])
        self.assertIn("Hello old world", source["text"])
        self.assertEqual(build_review(self.store, self.pid, new_rid, "previous")["stats"]["changes"], 0)
        old_main = self.store.snapshot_root(self.pid, self.r0).joinpath("main.tex")
        old_bytes = old_main.read_bytes()
        changed_text = source["text"].replace("Hello old world.", "Hello freshly edited world.")
        saved = self.store.save_main_source(self.pid, new_rid, changed_text)
        self.assertTrue(saved["ok"])
        self.assertNotEqual(saved["round"]["digest"], self.project["rounds"][0]["digest"])
        self.assertTrue(saved["round"]["editable"])
        self.assertEqual(saved["round"]["origin"], "manual_copy")
        self.assertEqual(old_main.read_bytes(), old_bytes)  # baseline snapshot is untouched
        self.assertEqual(
            self.store.snapshot_root(self.pid, new_rid).joinpath("main.tex").read_text(encoding="utf-8"),
            changed_text,
        )
        self.assertEqual(self.store.get_main_source(self.pid, new_rid)["text"], changed_text)
        review = build_review(self.store, self.pid, new_rid, "previous")
        self.assertEqual(review["stats"]["changes"], 1)
        self.assertEqual(review["changes"][0]["type"], "modified")
        inserted_words = [
            t["v"]
            for b in review["blocks"] if b.get("status") == "modified"
            for s in (b.get("segments") or []) if s["op"] == "insert"
            for t in s["tokens"]
        ]
        self.assertIn("freshly", inserted_words)
        # Adding another uploaded revision makes the manual draft historical/read-only.
        updated = self.store.add_revision(self.pid, {"main.tex": tex("\\section{Intro}\nAnother uploaded version.\n").encode()})
        self.assertFalse(updated["rounds"][1]["editable"])
        self.assertFalse(self.store.get_main_source(self.pid, new_rid)["editable"])
        with self.assertRaises(StoreError) as ro:
            self.store.save_main_source(self.pid, new_rid, changed_text + "\nMore text\n")
        self.assertEqual(ro.exception.code, "round_readonly")

    def test_latest_uploaded_revision_is_editable_and_compares_with_previous(self):
        original = "\\section{Intro}\nHello old world.\n"
        uploaded = "\\section{Intro}\nHello freshly uploaded world.\n"
        project = self.store.create_project("Upload Edit", {"main.tex": tex(original).encode("utf-8")})
        pid, base_rid = project["id"], project["rounds"][0]["id"]
        base_bytes = self.store.get_main_source(pid, base_rid)["text"]
        uploaded_project = self.store.add_revision(pid, {"main.tex": tex(uploaded).encode("utf-8")}, label="上传的第二轮")
        rid = uploaded_project["rounds"][-1]["id"]
        self.assertEqual(uploaded_project["rounds"][-1]["origin"], "upload")
        self.assertTrue(uploaded_project["rounds"][-1]["editable"])
        self.assertFalse(uploaded_project["rounds"][0]["editable"])
        self.assertTrue(self.store.get_main_source(pid, rid)["editable"])
        edited_text = uploaded.replace("freshly uploaded", "directly edited uploaded")
        saved = self.store.save_main_source(pid, rid, edited_text)
        self.assertTrue(saved["ok"])
        self.assertEqual(saved["round"]["id"], rid)
        self.assertEqual(saved["round"]["origin"], "upload")
        self.assertEqual(len(saved["project"]["rounds"]), 2)  # no hidden copy
        self.assertEqual(self.store.get_main_source(pid, base_rid)["text"], base_bytes)
        review = build_review(self.store, pid, rid, "previous")
        self.assertGreater(review["stats"]["changes"], 0)
        self.assertIn("directly edited uploaded", self.store.get_main_source(pid, rid)["text"])
        # The local patch path writes the uploaded latest round in place too.
        actual = self.store.get_main_source(pid, rid)["text"]
        word = "directly"
        start = actual.index(word)
        patched = self.store.apply_main_patch(
            pid,
            rid,
            start,
            start + len(word),
            word,
            "explicitly",
            base_digest=saved["round"]["digest"],
        )
        self.assertFalse(patched["created_copy"])
        self.assertEqual(patched["round"]["id"], rid)
        self.assertEqual(len(patched["project"]["rounds"]), 2)
        self.assertIn("explicitly edited uploaded", self.store.get_main_source(pid, rid)["text"])
        # Once a newer revision arrives, the edited upload becomes a read-only snapshot.
        newer = self.store.add_revision(pid, {"main.tex": tex("\\section{Intro}\nBrand new chapter.\n").encode("utf-8")})
        self.assertEqual(len(newer["rounds"]), 3)
        self.assertFalse(newer["rounds"][1]["editable"])
        self.assertTrue(newer["rounds"][2]["editable"])
        self.assertFalse(self.store.get_main_source(pid, rid)["editable"])
        with self.assertRaises(StoreError) as ro:
            self.store.save_main_source(pid, rid, edited_text + "\nmore\n")
        self.assertEqual(ro.exception.code, "round_readonly")

    def test_existing_upload_latest_flag_is_normalized_on_read_and_copy_delete(self):
        project = self.store.create_project("Normalize Upload", {"main.tex": tex("\\section{Intro}\nOriginal wording.\n").encode("utf-8")})
        pid = project["id"]
        rev = self.store.add_revision(pid, {"main.tex": tex("\\section{Intro}\nUploaded wording.\n").encode("utf-8")})
        rid = rev["rounds"][-1]["id"]
        # Simulate a project last written by TexProof 1.2.0: latest upload marked false.
        raw_path = self.store._project_dir(pid) / "project.json"
        raw = json.loads(raw_path.read_text(encoding="utf-8"))
        raw["rounds"][-1]["editable"] = False
        raw_path.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
        reopened = Store(self.tmp / "data", None)
        listed = next(p for p in reopened.list_projects() if p["id"] == pid)
        self.assertTrue(listed["rounds"][-1]["editable"])
        loaded = reopened.get_project(pid)
        self.assertTrue(loaded["rounds"][-1]["editable"])
        self.assertTrue(reopened.get_main_source(pid, rid)["editable"])
        saved = reopened.save_main_source(pid, rid, "\\section{Intro}\nUploaded wording, then edited.\n")
        self.assertTrue(saved["ok"])
        stored = json.loads(raw_path.read_text(encoding="utf-8"))
        self.assertTrue(stored["rounds"][-1]["editable"])
        # A manual copy is still deletable; deleting it revives the uploaded
        # previous round's editability instead of leaving it read-only.
        copied = reopened.clone_latest_revision(pid)
        copy_rid = copied["rounds"][-1]["id"]
        self.assertFalse(copied["rounds"][-2]["editable"])
        self.assertTrue(copied["rounds"][-1]["editable"])
        restored = reopened.delete_latest_working_copy(pid, copy_rid)
        self.assertTrue(restored["rounds"][-1]["editable"])
        self.assertEqual(restored["rounds"][-1]["origin"], "upload")
        self.assertTrue(reopened.save_main_source(pid, rid, "\\section{Intro}\nEditable again.\n")["ok"])

    def test_delete_latest_manual_copy_and_http_route(self):
        first = self.store.clone_latest_revision(self.pid)
        rid1 = first["rounds"][-1]["id"]
        second = self.store.clone_latest_revision(self.pid)
        rid2 = second["rounds"][-1]["id"]
        with self.assertRaises(StoreError) as older:
            self.store.delete_latest_working_copy(self.pid, rid1)
        self.assertEqual(older.exception.code, "round_not_latest")
        server = make_server("127.0.0.1", 0, self.store)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            req = Request(f"{base}/api/projects/{self.pid}/rounds/{rid2}", method="DELETE")
            with urlopen(req) as resp:
                result = json.loads(resp.read())
            self.assertTrue(result["ok"])
            self.assertEqual(result["deleted_round_id"], rid2)
            self.assertEqual([r["id"] for r in result["project"]["rounds"]], [self.r0, rid1])
            restored = result["project"]["rounds"][-1]
            self.assertTrue(restored["editable"])  # the previous manual copy becomes current again
            self.assertFalse((self.store._project_dir(self.pid) / "rounds" / rid2).exists())
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)
        # Deleting the remaining manual copy returns to the read-only baseline.
        after = self.store.delete_latest_working_copy(self.pid, rid1)
        self.assertEqual(len(after["rounds"]), 1)
        self.assertFalse(after["rounds"][0]["editable"])
        with self.assertRaises(StoreError) as baseline:
            self.store.delete_latest_working_copy(self.pid, self.r0)
        self.assertEqual(baseline.exception.code, "round_not_deletable")
        # The latest uploaded revision can be discarded like a working copy;
        # the original baseline still cannot be deleted.
        uploaded = self.store.add_revision(self.pid, {"main.tex": tex("\\section{Intro}\nUploaded round.\n").encode()})
        uploaded_rid = uploaded["rounds"][-1]["id"]
        deleted_upload = self.store.delete_latest_working_copy(self.pid, uploaded_rid)
        self.assertEqual(len(deleted_upload["rounds"]), 1)
        self.assertFalse(deleted_upload["rounds"][0]["editable"])
        with self.assertRaises(StoreError) as baseline_again:
            self.store.delete_latest_working_copy(self.pid, self.r0)
        self.assertEqual(baseline_again.exception.code, "round_not_deletable")

    def test_delete_latest_uploaded_revision_discards_its_edits_and_returns_to_previous(self):
        backend = self.store.create_project(
            "Discard Uploaded Pass",
            {"main.tex": tex("\\section{Intro}\nOriginal baseline text.\n").encode("utf-8")},
        )
        pid, baseline_rid = backend["id"], backend["rounds"][0]["id"]
        baseline_text = self.store.get_main_source(pid, baseline_rid)["text"]
        first = self.store.add_revision(pid, {"main.tex": tex("\\section{Intro}\nFirst uploaded pass.\n").encode("utf-8")}, label="第一轮")
        first_rid = first["rounds"][-1]["id"]
        first_text = self.store.get_main_source(pid, first_rid)["text"]
        first_edit = first_text.replace("First uploaded pass.", "First uploaded pass, then hand edited.")
        self.assertTrue(self.store.save_main_source(pid, first_rid, first_edit)["ok"])
        second = self.store.add_revision(pid, {"main.tex": tex("\\section{Intro}\nSecond uploaded pass.\n").encode("utf-8")}, label="第二轮")
        second_rid = second["rounds"][-1]["id"]
        second_text = self.store.get_main_source(pid, second_rid)["text"]
        second_edit = second_text.replace("Second uploaded pass.", "Second uploaded pass, then hand edited.")
        self.assertTrue(self.store.save_main_source(pid, second_rid, second_edit)["ok"])
        project_dir = self.store._project_dir(pid)
        discarded = self.store.delete_latest_working_copy(pid, second_rid)
        self.assertEqual([r["id"] for r in discarded["rounds"]], [baseline_rid, first_rid])
        self.assertEqual(discarded["rounds"][-1]["origin"], "upload")
        self.assertTrue(discarded["rounds"][-1]["editable"])
        self.assertEqual(self.store.get_main_source(pid, first_rid)["text"], first_edit)
        self.assertEqual(self.store.get_main_source(pid, baseline_rid)["text"], baseline_text)
        self.assertFalse((project_dir / "rounds" / second_rid).exists())
        with self.assertRaises(StoreError) as gone:
            self.store.get_main_source(pid, second_rid)
        self.assertEqual(gone.exception.code, "round_not_found")
        # Deleting the remaining uploaded round returns to the untouched baseline.
        remaining = self.store.delete_latest_working_copy(pid, first_rid)
        self.assertEqual(len(remaining["rounds"]), 1)
        self.assertEqual(remaining["rounds"][0]["id"], baseline_rid)
        self.assertFalse(remaining["rounds"][0]["editable"])
        self.assertEqual(self.store.get_main_source(pid, baseline_rid)["text"], baseline_text)

    def test_project_folder_home_registry_and_revision_paths(self):
        home = self.tmp / "global-home"
        store = Store(home, None)
        paper = self.tmp / "my-paper"
        paper.mkdir()
        original = tex("\\section{Intro}\nHello from a folder project.\n")
        (paper / "main.tex").write_text(original, encoding="utf-8")
        (paper / "figs").mkdir()
        (paper / "figs" / "one.png").write_bytes(b"figure-one")
        project, created = store.create_project_from_folder(paper, title="Folder Paper")
        self.assertTrue(created)
        pid = project["id"]
        rid0 = project["rounds"][0]["id"]
        self.assertEqual(project["root"], str(paper.resolve()))
        hidden = paper / ".texproof"
        self.assertTrue((hidden / "project.json").is_file())
        self.assertEqual((hidden / "rounds" / rid0 / "files" / "main.tex").read_text(encoding="utf-8"), original)
        # The actual snapshot lives inside the chosen project folder, not in home.
        self.assertFalse((home / "projects" / pid).exists())
        registry = json.loads((home / "projects.json").read_text(encoding="utf-8"))
        self.assertEqual([row["id"] for row in registry["projects"]], [pid])
        self.assertEqual(registry["projects"][0]["root"], str(paper.resolve()))
        # A fresh store sees the project without re-entering any files.
        store2 = Store(home, None)
        listed = store2.list_projects()
        self.assertEqual([p["id"] for p in listed], [pid])
        self.assertEqual(listed[0]["root"], str(paper.resolve()))
        self.assertEqual(len(store2.get_project(pid)["rounds"]), 1)
        # Add a revision from another folder; only main.tex is supplied,
        # so the previous image continues to overlay the new snapshot.
        revised = self.tmp / "revised-folder"
        revised.mkdir()
        revised_text = tex("\\section{Intro}\nHello from a revised folder.\n")
        (revised / "main.tex").write_text(revised_text, encoding="utf-8")
        project2 = store2.add_revision_from_folder(pid, revised, label="外部修改稿")
        self.assertEqual(len(project2["rounds"]), 2)
        rid1 = project2["rounds"][-1]["id"]
        snap2 = hidden / "rounds" / rid1 / "files"
        self.assertEqual((snap2 / "main.tex").read_text(encoding="utf-8"), revised_text)
        self.assertEqual((snap2 / "figs" / "one.png").read_bytes(), b"figure-one")
        # Re-opening an already initialized folder reuses the project.
        reopened, created_again = store2.create_project_from_folder(paper)
        self.assertFalse(created_again)
        self.assertEqual(reopened["id"], pid)
        self.assertEqual(len(reopened["rounds"]), 2)
        # Editing the project folder directly and adding that same folder
        # creates a new snapshot while skipping .texproof itself.
        direct_text = tex("\\section{Intro}\nHello after external edit.\n")
        (paper / "main.tex").write_text(direct_text, encoding="utf-8")
        project3 = store2.add_revision_from_folder(pid, paper, label="同文件夹修改")
        self.assertEqual(len(project3["rounds"]), 3)
        snap3 = hidden / "rounds" / project3["rounds"][-1]["id"] / "files"
        self.assertEqual((snap3 / "main.tex").read_text(encoding="utf-8"), direct_text)
        self.assertFalse((snap3 / ".texproof").exists())
        # Moving the project folder and selecting it again re-registers the
        # same project at its new path.
        moved = self.tmp / "moved-paper"
        shutil.move(str(paper), str(moved))
        store3 = Store(home, None)
        self.assertFalse(any(p["id"] == pid for p in store3.list_projects()))
        moved_project, created_new = store3.create_project_from_folder(moved)
        self.assertFalse(created_new)
        self.assertEqual(moved_project["id"], pid)
        self.assertEqual(moved_project["root"], str(moved.resolve()))
        self.assertTrue(any(p["id"] == pid and p["root"] == str(moved.resolve()) for p in store3.list_projects()))

    def test_project_folder_with_separate_original_and_archive(self):
        home = self.tmp / "separate-home"
        store = Store(home, None)
        project_folder = self.tmp / "project-container"
        project_folder.mkdir()
        original_folder = self.tmp / "original-paper"
        original_folder.mkdir()
        original_text = tex("\\section{Intro}\nOriginal text in a separate folder.\n")
        (original_folder / "main.tex").write_text(original_text, encoding="utf-8")
        (original_folder / "notes.txt").write_text("original extra", encoding="utf-8")
        project, created = store.create_project_from_folder(
            project_folder,
            original_folder=original_folder,
            title="Separate Original",
        )
        self.assertTrue(created)
        pid = project["id"]
        self.assertEqual(project["root"], str(project_folder.resolve()))
        self.assertEqual(project["original_folder"], str(original_folder.resolve()))
        self.assertFalse(project["original_is_project"])
        self.assertFalse(project["archived"])
        hidden = project_folder / ".texproof"
        self.assertTrue((hidden / "project.json").is_file())
        self.assertFalse((original_folder / ".texproof").exists())
        snap0 = hidden / "rounds" / project["rounds"][0]["id"] / "files"
        self.assertEqual((snap0 / "main.tex").read_text(encoding="utf-8"), original_text)
        self.assertEqual((snap0 / "notes.txt").read_text(encoding="utf-8"), "original extra")
        # Reopening the project folder keeps the original-folder distinction.
        reopened, created_again = store.create_project_from_folder(project_folder)
        self.assertFalse(created_again)
        self.assertEqual(reopened["original_folder"], str(original_folder.resolve()))
        self.assertFalse(reopened["original_is_project"])
        # A revision folder still overlays only its named files.
        revised = self.tmp / "separate-revised"
        revised.mkdir()
        changed = tex("\\section{Intro}\nRevised text from another folder.\n")
        (revised / "main.tex").write_text(changed, encoding="utf-8")
        project2 = store.add_revision_from_folder(pid, revised, label="独立修改稿")
        self.assertEqual(len(project2["rounds"]), 2)
        snap1 = hidden / "rounds" / project2["rounds"][-1]["id"] / "files"
        self.assertEqual((snap1 / "main.tex").read_text(encoding="utf-8"), changed)
        self.assertTrue((snap1 / "notes.txt").is_file())
        # Archiving hides the paper from the active list in the UI but keeps
        # every round and snapshot available for restore.
        archived = store.set_project_archived(pid, True)
        self.assertTrue(archived["archived"])
        self.assertTrue(archived["archived_at"])
        self.assertEqual(len(archived["rounds"]), 2)
        listed = next(p for p in Store(home, None).list_projects() if p["id"] == pid)
        self.assertTrue(listed["archived"])
        self.assertEqual(len(listed["rounds"]), 2)
        restored = store.set_project_archived(pid, False)
        self.assertFalse(restored["archived"])
        self.assertIsNone(restored["archived_at"])
        self.assertEqual(len(restored["rounds"]), 2)
        self.assertTrue((hidden / "project.json").is_file())

    def test_preferences_and_ai_settings_persist_across_store_instances(self):
        home = self.tmp / "global-settings"
        store = Store(home, None)
        self.assertEqual(store.get_preferences(), {"auto_card_on_create": False, "card_update_interval": 1})
        saved = store.save_preferences({"auto_card_on_create": True, "card_update_interval": 3})
        self.assertEqual(saved, {"auto_card_on_create": True, "card_update_interval": 3})
        with self.assertRaises(StoreError):
            store.save_preferences({"auto_card_on_create": True, "card_update_interval": -1})
        with self.assertRaises(StoreError):
            store.save_preferences({"auto_card_on_create": True, "card_update_interval": True})
        store.save_ai_settings(
            {"base_url": "https://api.deepseek.com/anthropic", "api_key": "sk-persisted-test-123456", "model": "deepseek-flash", "reasoning_effort": "high", "protocol": "anthropic"}
        )
        fresh = Store(home, None)
        self.assertEqual(fresh.get_preferences(), {"auto_card_on_create": True, "card_update_interval": 3})
        public = fresh.get_ai_settings_public()
        self.assertTrue(public["configured"])
        self.assertEqual(public["model"], "deepseek-flash")
        self.assertTrue(public["has_api_key"])
        self.assertNotIn("api_key", public)

    def test_delete_word_removes_word_and_one_adjacent_space(self):
        source = self.store.get_main_source(self.pid, self.r0)["text"]
        start = source.index("old")
        result = edit_service.delete_word(
            self.store,
            self.pid,
            {
                "round_id": self.r0,
                "base_digest": self.project["rounds"][0]["digest"],
                "start": start,
                "end": start + 3,
                "expected_text": "old",
            },
        )
        self.assertTrue(result["created_copy"])
        self.assertTrue(result["round"]["editable"])
        new_text = self.store.get_main_source(self.pid, result["round"]["id"])["text"]
        self.assertIn("Hello world.", new_text)
        self.assertNotIn("Hello old world", new_text)
        # Deleting inside an editable round does not create another version.
        start2 = new_text.index("second")
        second = edit_service.delete_word(
            self.store,
            self.pid,
            {
                "round_id": result["round"]["id"],
                "base_digest": result["round"]["digest"],
                "start": start2,
                "end": start2 + len("second"),
                "expected_text": "second",
            },
        )
        self.assertFalse(second["created_copy"])
        text2 = self.store.get_main_source(self.pid, second["round"]["id"])["text"]
        self.assertIn("A paragraph remains stable.", text2)
        # At punctuation, the preceding space is removed instead.
        start3 = text2.index("stable")
        third = edit_service.delete_word(
            self.store,
            self.pid,
            {
                "round_id": second["round"]["id"],
                "base_digest": second["round"]["digest"],
                "start": start3,
                "end": start3 + len("stable"),
                "expected_text": "stable",
            },
        )
        text3 = self.store.get_main_source(self.pid, third["round"]["id"])["text"]
        self.assertIn("A paragraph remains.", text3)
        with self.assertRaises(StoreError) as stale:
            edit_service.delete_word(
                self.store,
                self.pid,
                {"round_id": second["round"]["id"], "base_digest": second["round"]["digest"], "start": start3, "end": start3 + 6, "expected_text": "stable"},
            )
        self.assertEqual(stale.exception.code, "source_changed")
        with self.assertRaises(StoreError) as bad:
            edit_service.delete_word(
                self.store,
                self.pid,
                {"round_id": third["round"]["id"], "base_digest": third["round"]["digest"], "start": 0, "end": 1, "expected_text": " "},
            )
        self.assertEqual(bad.exception.code, "invalid_word_delete")

    def test_revert_options_and_revert_passage_to_selected_version(self):
        original = "The original paragraph explains the early method in detail."
        first = "The first revised paragraph describes the improved method in detail."
        latest = "The latest varied paragraph presents the final method in detail."
        base = "This stable paragraph stays unchanged."
        project = self.store.create_project(
            "Revert Test",
            {"main.tex": tex("\\section{Intro}\n" + original + "\n\n" + base + "\n").encode("utf-8")},
        )
        pid, rid0 = project["id"], project["rounds"][0]["id"]
        rev1 = self.store.add_revision(pid, {"main.tex": tex("\\section{Intro}\n" + first + "\n\n" + base + "\n").encode("utf-8")}, label="第一轮")
        rev2 = self.store.add_revision(pid, {"main.tex": tex("\\section{Intro}\n" + latest + "\n\n" + base + "\n").encode("utf-8")}, label="第二轮")
        rid1, rid2 = rev1["rounds"][-1]["id"], rev2["rounds"][-1]["id"]
        current_text = self.store.get_main_source(pid, rid2)["text"]
        point = current_text.index("varied")
        opts = edit_service.revert_options(self.store, pid, {"round_id": rid2, "start": point})
        self.assertEqual([o["round_id"] for o in opts["options"]], [rid1, rid0])
        self.assertTrue(all(o["available"] and o["changed"] for o in opts["options"]))
        self.assertIn("first revised paragraph", opts["options"][0]["preview"])
        self.assertIn("original paragraph", opts["options"][1]["preview"])
        self.assertIn("latest varied paragraph", opts["current_preview"])
        result = edit_service.revert_to_round(
            self.store,
            pid,
            {"round_id": rid2, "base_digest": rev2["rounds"][-1]["digest"], "start": point, "source_round_id": rid0},
        )
        self.assertFalse(result["created_copy"])  # the latest upload is editable in place
        self.assertEqual(result["reverted_from"]["round_id"], rid0)
        new_rid = result["round"]["id"]
        self.assertEqual(new_rid, rid2)
        new_text = self.store.get_main_source(pid, new_rid)["text"]
        self.assertIn(original, new_text)
        self.assertIn(base, new_text)
        self.assertNotIn("latest varied paragraph", new_text)
        self.assertNotIn("latest varied paragraph", self.store.get_main_source(pid, rid2)["text"])
        # A second revert can target a different historical version.
        point = new_text.index("original paragraph")
        second = edit_service.revert_to_round(
            self.store,
            pid,
            {"round_id": new_rid, "base_digest": result["round"]["digest"], "start": point, "source_round_id": rid1},
        )
        self.assertFalse(second["created_copy"])
        text2 = self.store.get_main_source(pid, new_rid)["text"]
        self.assertIn(first, text2)
        self.assertIn(base, text2)
        self.assertNotIn(original, text2)

    def test_update_round_meta_only_changes_label_and_note(self):
        project = self.store.clone_latest_revision(self.pid, label="旧标题")
        rid = project["rounds"][-1]["id"]
        before = project["rounds"][-1]
        updated = self.store.update_round_meta(self.pid, rid, label="第二轮精修", note="压缩引言并更新图注")
        after = updated["rounds"][-1]
        self.assertEqual(after["label"], "第二轮精修")
        self.assertEqual(after["note"], "压缩引言并更新图注")
        for key in ("digest", "seq", "origin", "editable", "file_count", "bytes", "created_at"):
            self.assertEqual(after[key], before[key])
        with self.assertRaises(StoreError):
            self.store.update_round_meta(self.pid, rid, label="   ", note="")
        with self.assertRaises(StoreError):
            self.store.update_round_meta(self.pid, "r-doesnotexist", label="x", note="")
        fresh = Store(self.tmp / "data", None)
        self.assertEqual(fresh.get_project(self.pid)["rounds"][-1]["label"], "第二轮精修")

    def test_schema_migration_backs_up_and_preserves_v1_settings_and_projects(self):
        home = self.tmp / "migration-home"
        store = Store(home, None)
        paper = self.tmp / "migration-paper"
        paper.mkdir()
        (paper / "main.tex").write_text(tex("\\section{Intro}\nMigration keeps this text.\n"), encoding="utf-8")
        project, _ = store.create_project_from_folder(paper, title="Legacy Project")
        pid = project["id"]
        rev = store.add_revision(project["id"], {"main.tex": tex("\\section{Intro}\nMigration keeps this changed text.\n").encode("utf-8")}, label="旧轮标题", note="旧轮备注")
        rid = rev["rounds"][-1]["id"]
        store.save_ai_settings({"protocol": "openai", "base_url": "https://api.deepseek.com", "api_key": "sk-legacy-test-123456", "model": "deepseek-flash", "reasoning_effort": "medium"})
        store.save_preferences({"auto_card_on_create": True, "card_update_interval": 3})
        project_dir = store._project_dir(pid)
        # Recreate the 1.0.x shape: no format_version fields.
        for path in (home / "projects.json", home / "ai_settings.json", home / "preferences.json", project_dir / "project.json"):
            raw = json.loads(path.read_text(encoding="utf-8"))
            raw.pop("format_version", None)
            raw.pop("version", None)
            if path.name == "ai_settings.json":
                raw["legacy_extra_setting"] = "keep me"
            if path.name == "preferences.json":
                raw["legacy_extra_preference"] = ["keep", "me"]
            if path.name == "project.json":
                raw["legacy_extra_project"] = {"keep": True}
                raw["rounds"][-1]["legacy_round_marker"] = "keep-round"
            path.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
        digest_before = compute_snapshot_digest(project_dir / "rounds" / rid / "files")
        migrated = Store(home, None)
        self.assertEqual(migrated.get_project(pid)["title"], "Legacy Project")
        self.assertEqual(migrated.get_project(pid)["rounds"][-1]["label"], "旧轮标题")
        self.assertEqual(migrated.get_project(pid)["rounds"][-1]["note"], "旧轮备注")
        self.assertEqual(migrated.get_ai_settings_public()["model"], "deepseek-flash")
        self.assertTrue(migrated.get_ai_settings_public()["has_api_key"])
        self.assertEqual(migrated.get_preferences(), {"auto_card_on_create": True, "card_update_interval": 3})
        # Unknown keys from the older format survive the migration.
        raw_project = json.loads((project_dir / "project.json").read_text(encoding="utf-8"))
        self.assertEqual(raw_project["format_version"], 2)
        self.assertEqual(raw_project["legacy_extra_project"], {"keep": True})
        self.assertEqual(raw_project["rounds"][-1]["legacy_round_marker"], "keep-round")
        raw_settings = json.loads((home / "ai_settings.json").read_text(encoding="utf-8"))
        self.assertEqual(raw_settings["legacy_extra_setting"], "keep me")
        raw_prefs = json.loads((home / "preferences.json").read_text(encoding="utf-8"))
        self.assertEqual(raw_prefs["legacy_extra_preference"], ["keep", "me"])
        # A pre-migration backup exists for global files and project metadata.
        global_backups = list((home / "backups").glob("pre-v*-to-v2-*"))
        self.assertTrue(global_backups and (global_backups[0] / "ai_settings.json").is_file())
        project_backups = list((project_dir / "backups").glob("pre-v*-to-v2-*"))
        self.assertTrue(project_backups and (project_backups[0] / "project.json").is_file())
        # Snapshot content is byte-for-byte untouched.
        self.assertEqual(compute_snapshot_digest(project_dir / "rounds" / rid / "files"), digest_before)
        self.assertEqual((project_dir / "rounds" / rid / "files" / "main.tex").read_text(encoding="utf-8"), tex("\\section{Intro}\nMigration keeps this changed text.\n"))

    def test_http_source_workbench_clone_and_save(self):
        store = Store(self.tmp / "source-api-data", None)
        server = make_server("127.0.0.1", 0, store)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_address[1]}"

        def call(method: str, path: str, payload: dict | None = None):
            req = Request(
                base + path,
                data=None if payload is None else json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method=method,
            )
            return json.loads(urlopen(req).read())

        try:
            original = tex("\\section{Intro}\nOriginal source sentence.\n")
            created = call("POST", "/api/projects", {"title": "网页修订测试", "files": upload_files({"main.tex": original.encode()})})["project"]
            pid, r0 = created["id"], created["rounds"][0]["id"]
            baseline_source = call("GET", f"/api/projects/{pid}/rounds/{r0}/source")
            self.assertFalse(baseline_source["editable"])
            with self.assertRaises(HTTPError) as locked:
                call("PUT", f"/api/projects/{pid}/rounds/{r0}/source", {"text": "something else"})
            self.assertEqual(locked.exception.code, 409)
            locked.exception.close()
            copied = call("POST", f"/api/projects/{pid}/revisions/copy", {})["project"]
            self.assertEqual(len(copied["rounds"]), 2)
            rid = copied["rounds"][1]["id"]
            self.assertTrue(copied["rounds"][1]["editable"])
            self.assertEqual(copied["rounds"][1]["origin"], "manual_copy")
            source = call("GET", f"/api/projects/{pid}/rounds/{rid}/source")
            self.assertTrue(source["editable"])
            self.assertEqual(source["text"], original)
            edited = original.replace("Original source sentence.", "Manual sentence written in TeX.")
            saved = call("PUT", f"/api/projects/{pid}/rounds/{rid}/source", {"text": edited})
            self.assertTrue(saved["ok"])
            self.assertEqual(saved["round"]["id"], rid)
            self.assertNotEqual(saved["round"]["digest"], copied["rounds"][1]["digest"])
            review = call("GET", f"/api/projects/{pid}/rounds/{rid}/review?scope=previous")
            self.assertEqual(review["stats"]["changes"], 1)
            self.assertEqual(call("GET", f"/api/projects/{pid}/rounds/{rid}/source")["text"], edited)
            self.assertIn("Original source sentence", urlopen(f"{base}/api/projects/{pid}/rounds/{r0}/download/main").read().decode("utf-8"))
            # Copying again retires the old editable round.
            copied_again = call("POST", f"/api/projects/{pid}/revisions/copy", {})["project"]
            self.assertEqual(len(copied_again["rounds"]), 3)
            self.assertFalse(copied_again["rounds"][1]["editable"])
            self.assertTrue(copied_again["rounds"][2]["editable"])
            with self.assertRaises(HTTPError) as ro:
                call("PUT", f"/api/projects/{pid}/rounds/{rid}/source", {"text": edited + "\nLate edit\n"})
            self.assertEqual(ro.exception.code, 409)
            ro.exception.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_path_validation(self):
        for bad in ("../secret.tex", "/etc/passwd", "C:/Windows/win.ini", "a/../../b.tex", ".git/config"):
            with self.assertRaises(StoreError):
                validate_rel_path(bad)
        self.assertEqual(validate_rel_path(r"figures\\plot.pdf"), "figures/plot.pdf")

    def test_main_file_detection(self):
        root = self.tmp / "paper"
        root.mkdir()
        (root / "appendix.tex").write_text("no document here", encoding="utf-8")
        (root / "paper.tex").write_text(tex("Hello."), encoding="utf-8")
        self.assertEqual(detect_main_file(root), "paper.tex")

    def test_http_api_roundtrip_and_downloads(self):
        files = {
            "main.tex": tex("\\section{Intro}\nHTTP round trip test.\n").encode(),
            "fig.png": b"asset",
        }
        server = make_server("127.0.0.1", 0, Store(self.tmp / "api-data", None))
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            state = json.loads(urlopen(base + "/api/state").read())
            self.assertEqual(state["projects"], [])
            req = Request(
                base + "/api/projects",
                data=json.dumps({"title": "API 论文", "files": upload_files(files)}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            created = json.loads(urlopen(req).read())["project"]
            self.assertEqual(created["title"], "API 论文")
            pid, rid0 = created["id"], created["rounds"][0]["id"]
            review0 = json.loads(urlopen(f"{base}/api/projects/{pid}/rounds/{rid0}/review?scope=previous").read())
            self.assertEqual(review0["stats"]["changes"], 0)
            self.assertTrue(review0["is_baseline"])
            rev = Request(
                f"{base}/api/projects/{pid}/revisions",
                data=json.dumps({"label": "第二轮", "files": upload_files({"main.tex": tex("\\section{Intro}\nA different HTTP round trip test.\n").encode()})}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            updated = json.loads(urlopen(rev).read())["project"]
            rid1 = updated["rounds"][1]["id"]
            review1 = json.loads(urlopen(f"{base}/api/projects/{pid}/rounds/{rid1}/review?scope=previous").read())
            self.assertEqual(review1["stats"]["changes"], 1)
            self.assertEqual(review1["to_round"]["label"], "第二轮")
            tex_bytes = urlopen(f"{base}/api/projects/{pid}/rounds/{rid1}/download/main").read()
            self.assertIn(b"different HTTP round trip", tex_bytes)
            zip_bytes = urlopen(f"{base}/api/projects/{pid}/rounds/{rid1}/download/zip").read()
            with zipfile.ZipFile(BytesIO(zip_bytes)) as zf:
                self.assertIn("main.tex", zf.namelist())
                self.assertIn("fig.png", zf.namelist())
            static = urlopen(base + "/").read()
            self.assertIn("TexProof".encode("utf-8"), static)
            with self.assertRaises(HTTPError) as err:
                urlopen(base + "/api/projects/" + pid + "/rounds/not-a-round/review")
            self.assertEqual(err.exception.code, 404)
            err.exception.close()
            # One request can create a project from an explicitly chosen pair.
            pair_req = Request(
                base + "/api/projects",
                data=json.dumps({
                    "title": "成对导入",
                    "files": upload_files({"main.tex": tex("\\section{Intro}\nOriginal wording here.\n").encode()}),
                    "revised_files": upload_files({"main.tex": tex("\\section{Intro}\nChosen revision wording here.\n").encode()}),
                    "revision_label": "第一遍润色",
                    "revision_note": "自行选择的两版",
                }).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            pair_project = json.loads(urlopen(pair_req).read())["project"]
            self.assertEqual([r["label"] for r in pair_project["rounds"]], ["原稿", "第一遍润色"])
            pair_rid = pair_project["rounds"][1]["id"]
            pair_review = json.loads(urlopen(f"{base}/api/projects/{pair_project['id']}/rounds/{pair_rid}/review?scope=previous").read())
            self.assertEqual(pair_review["stats"]["changes"], 1)
            self.assertEqual(pair_review["macro_defs"], {"old": {}, "new": {}})
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_http_folder_project_preferences_and_revision(self):
        home = self.tmp / "http-folder-home"
        store = Store(home, None)
        server = make_server("127.0.0.1", 0, store)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_address[1]}"

        def call(method: str, path: str, payload: dict | None = None):
            req = Request(
                base + path,
                data=json.dumps(payload).encode("utf-8") if payload is not None else None,
                headers={"Content-Type": "application/json"} if payload is not None else {},
                method=method,
            )
            return json.loads(urlopen(req).read())

        try:
            paper = self.tmp / "http-paper-folder"
            paper.mkdir()
            (paper / "main.tex").write_text(tex("\\section{Intro}\nFolder HTTP original.\n"), encoding="utf-8")
            self.assertEqual(call("GET", "/api/preferences"), {"auto_card_on_create": False, "card_update_interval": 1})
            self.assertEqual(
                call("PUT", "/api/preferences", {"auto_card_on_create": True, "card_update_interval": 3}),
                {"auto_card_on_create": True, "card_update_interval": 3},
            )
            created = call("POST", "/api/projects/from-folder", {"folder": str(paper), "title": "HTTP Folder"})
            self.assertTrue(created["created"])
            project = created["project"]
            self.assertEqual(project["title"], "HTTP Folder")
            self.assertEqual(project["root"], str(paper.resolve()))
            self.assertTrue((paper / ".texproof" / "project.json").is_file())
            self.assertEqual(created["card_update"]["reason"], "ai_not_configured")
            pid = project["id"]
            revised = self.tmp / "http-paper-folder-v2"
            revised.mkdir()
            (revised / "main.tex").write_text(tex("\\section{Intro}\nFolder HTTP revised.\n"), encoding="utf-8")
            added = call("POST", f"/api/projects/{pid}/revisions/from-folder", {"folder": str(revised), "label": "外部版本"})
            self.assertEqual(len(added["project"]["rounds"]), 2)
            self.assertEqual(added["project"]["rounds"][-1]["label"], "外部版本")
            self.assertTrue((paper / ".texproof" / "rounds" / added["project"]["rounds"][-1]["id"] / "files" / "main.tex").is_file())
            named = call(
                "PUT",
                f"/api/projects/{pid}/rounds/{added['project']['rounds'][-1]['id']}/meta",
                {"label": "第二轮：核对图注", "note": "更新了图注并补充结论。"},
            )["project"]
            self.assertEqual(named["rounds"][-1]["label"], "第二轮：核对图注")
            self.assertEqual(named["rounds"][-1]["note"], "更新了图注并补充结论。")
            self.assertEqual(named["rounds"][-1]["digest"], added["project"]["rounds"][-1]["digest"])
            reopened = call("POST", "/api/projects/from-folder", {"folder": str(paper)})
            self.assertFalse(reopened["created"])
            self.assertEqual(reopened["project"]["id"], pid)
            self.assertEqual(len(reopened["project"]["rounds"]), 2)
            archived = call("POST", f"/api/projects/{pid}/archive", {"archived": True})["project"]
            self.assertTrue(archived["archived"])
            retired = call("POST", "/api/projects/from-folder", {"folder": str(paper)})["project"]
            self.assertTrue(retired["archived"])
            restored = call("POST", f"/api/projects/{pid}/archive", {"archived": False})["project"]
            self.assertFalse(restored["archived"])
            listed = call("GET", "/api/state")["projects"]
            self.assertTrue(any(p["id"] == pid and p["root"] == str(paper.resolve()) for p in listed))
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)


class SampleStoreTests(unittest.TestCase):
    def test_sample_store_review_and_relative_image_sizes(self):
        tmp = Path(tempfile.mkdtemp(prefix="texproof-sample-"))
        try:
            store = Store(tmp, SAMPLE)
            projects = store.list_projects()
            self.assertEqual(len(projects), 1)
            project = projects[0]
            self.assertTrue(project["is_demo"])
            self.assertEqual(len(project["rounds"]), 2)
            rid = project["rounds"][1]["id"]
            review = build_review(store, project["id"], rid, "previous")
            self.assertEqual(review["stats"]["changes"], 13)
            self.assertEqual(review["macro_defs"]["new"]["method"]["arity"], 0)
            self.assertEqual(review["macro_defs"]["new"]["method"]["body"], "Aurora")
            self.assertEqual(review["assets"], [])
            # Basic security checks around snapshot file resolution.
            self.assertIsNone(store.resolve_snapshot_file(project["id"], rid, "../project.json"))
            self.assertIsNone(store.resolve_snapshot_file(project["id"], rid, "does-not-exist.txt"))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
