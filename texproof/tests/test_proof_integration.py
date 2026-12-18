from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path
import shutil as sh

from texproof.proofs import ProofService
from texproof.store import Store
from texproof.document import parse_document

ROOT = Path(__file__).resolve().parents[2]
SAMPLE = ROOT / "texproof" / "demo"


@unittest.skipUnless(sh.which("latexmk") and sh.which("latexdiff") and SAMPLE.is_dir(), "需要 TeX Live（latexmk、latexdiff）与内置合成示例")
class ProofIntegrationTests(unittest.TestCase):
    def test_latexdiff_proof_compile_cache_and_pages(self):
        try:
            import fitz  # noqa: F401
        except Exception:
            self.skipTest("需要 PyMuPDF 来渲染页面")
        tmp = Path(tempfile.mkdtemp(prefix="texproof-proof-test-"))
        try:
            store = Store(tmp, SAMPLE)
            project = store.list_projects()[0]
            rid = project["rounds"][1]["id"]
            service = ProofService(store)
            meta = service.build(project["id"], rid, "previous", "diff")
            self.assertTrue(meta["ok"])
            self.assertGreaterEqual(meta["page_count"], 1)
            self.assertEqual(len(meta["pages"]), meta["page_count"])
            self.assertFalse(meta["cached"])
            self.assertTrue(meta["pages"][0]["url"].startswith(f"/api/proofs/{meta['key']}/pages/"))
            self.assertTrue(service.pdf_path(meta["key"]).is_file())
            self.assertTrue(service.page_path(meta["key"], 1).is_file())
            self.assertGreater(service.page_path(meta["key"], 1).stat().st_size, 10000)
            cached = service.build(project["id"], rid, "previous", "diff")
            self.assertTrue(cached["cached"])
            self.assertEqual(cached["key"], meta["key"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
