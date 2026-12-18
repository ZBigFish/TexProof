"""Compile real PDF proofs, including a latexdiff-marked proof, with caching.

TeX is optional at runtime.  When latexmk / latexdiff are available, the app
renders page images through PyMuPDF so the browser does not depend on a PDF
plugin.  All proofs are cached by content digest and never touch the original
paper folders.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
import uuid
from typing import Any

from .review import _select_rounds
from .store import Store, StoreError

PROOF_VERSION = "proof-v3"
RENDER_SCALE = 1.65


def _command(name: str) -> str | None:
    return shutil.which(name)


class ProofService:
    def __init__(self, store: Store):
        self.store = store
        self.cache = store.cache_dir / "proofs"
        self.cache.mkdir(parents=True, exist_ok=True)
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()

    def _lock_for(self, key: str) -> threading.Lock:
        with self._guard:
            lock = self._locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._locks[key] = lock
            return lock

    def _key(self, to_digest: str, from_digest: str | None, kind: str) -> str:
        h = hashlib.sha256()
        h.update(PROOF_VERSION.encode("ascii"))
        h.update(b"|")
        h.update(kind.encode("ascii"))
        h.update(b"|")
        h.update(to_digest.encode("ascii"))
        if kind in ("base", "diff") and from_digest:
            h.update(b"|")
            h.update(from_digest.encode("ascii"))
        return h.hexdigest()[:28]

    def _cached_meta(self, key: str) -> dict[str, Any] | None:
        meta_path = self.cache / key / "meta.json"
        if not meta_path.is_file():
            return None
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if meta.get("ok") and (self.cache / key / "proof.pdf").is_file():
                meta["cached"] = True
                return meta
        except Exception:
            return None
        return None

    @staticmethod
    def _tail_log(path: Path, n: int = 32) -> list[str]:
        if not path.is_file():
            return []
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except Exception:
            return []
        return text.splitlines()[-n:]

    @staticmethod
    def _extract_error(log_path: Path, stdout_path: Path) -> str:
        lines: list[str] = []
        if log_path.is_file():
            text = log_path.read_text(encoding="utf-8", errors="replace")
            for i, line in enumerate(text.splitlines()):
                if line.startswith("!") or "Fatal error" in line or "Undefined control sequence" in line or "Emergency stop" in line:
                    lines.extend(text.splitlines()[i : i + 4])
                    if len(lines) >= 12:
                        break
        if not lines and stdout_path.is_file():
            stdout_lines = stdout_path.read_text(encoding="utf-8", errors="replace").splitlines()
            for i, line in enumerate(stdout_lines):
                if line.startswith("!") or "Fatal error" in line:
                    lines.extend(stdout_lines[i : i + 5])
                    break
            if not lines:
                lines = stdout_lines[-14:]
        msg = "\n".join(lines).strip()
        return msg[:2500] or "TeX 引擎没有生成 PDF，请查看编译日志。"

    @staticmethod
    def _warnings(log_path: Path) -> list[str]:
        if not log_path.is_file():
            return []
        text = log_path.read_text(encoding="utf-8", errors="replace")
        warnings: list[str] = []
        seen: set[str] = set()
        for line in text.splitlines():
            s = line.strip()
            if not s:
                continue
            if (
                "Warning" in s
                and ("LaTeX" in s or s.startswith("Package") or "undefined" in s.lower() or "Reference" in s or "Citation" in s)
            ) or "There were undefined references" in s or "Label(s) may have changed" in s:
                # collapse very long wrapped lines
                s = s[:260]
                if s not in seen:
                    seen.add(s)
                    warnings.append(s)
        return warnings

    def _run(self, args: list[str], cwd: Path, stdout_path: Path, timeout: int = 240) -> tuple[int, str]:
        env = os.environ.copy()
        env.setdefault("max_print_line", "1000")
        creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if os.name == "nt" else 0
        with stdout_path.open("wb") as out:
            proc = subprocess.Popen(args, cwd=str(cwd), stdout=out, stderr=subprocess.STDOUT, env=env, creationflags=creationflags)
            try:
                code = proc.wait(timeout=timeout)
                return code, ""
            except subprocess.TimeoutExpired:
                try:
                    if os.name == "nt":
                        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, timeout=15)
                    else:
                        proc.kill()
                except Exception:
                    proc.kill()
                return 124, f"编译超过 {timeout} 秒，已中止。请检查文档是否包含耗时极大的排版内容。"

    def _render_pages(self, pdf_path: Path, out_dir: Path, public_key: str | None = None) -> tuple[int, list[dict[str, Any]], list[int]]:
        try:
            import fitz  # PyMuPDF
        except Exception as exc:
            raise StoreError("PDF 已生成，但缺少 PyMuPDF 来制作页面预览。请运行 pip install pymupdf 后重试。", 500, "missing_pymupdf") from exc
        pages_dir = out_dir / "pages"
        if pages_dir.exists():
            shutil.rmtree(pages_dir, ignore_errors=True)
        pages_dir.mkdir(parents=True, exist_ok=True)
        pages: list[dict[str, Any]] = []
        dims: list[int] = []
        doc = fitz.open(str(pdf_path))
        try:
            for idx in range(doc.page_count):
                page = doc.load_page(idx)
                matrix = fitz.Matrix(RENDER_SCALE, RENDER_SCALE)
                pix = page.get_pixmap(matrix=matrix, alpha=False)
                data = pix.tobytes("jpeg", jpg_quality=88)
                (pages_dir / f"page-{idx + 1:03d}.jpg").write_bytes(data)
                pages.append(
                    {
                        "page": idx + 1,
                        "width": pix.width,
                        "height": pix.height,
                        "url": f"/api/proofs/{public_key or out_dir.name}/pages/{idx + 1}",
                    }
                )
                dims.append(pix.height)
        finally:
            doc.close()
        return len(pages), pages, dims

    def build(self, pid: str, to_rid: str, scope: str, kind: str) -> dict[str, Any]:
        if kind not in ("current", "base", "diff"):
            raise StoreError("未知的校样类型。")
        raw_project = self.store._read_project(pid)
        from_round, to_round = _select_rounds(raw_project, to_rid, scope)
        if kind in ("base", "diff") and from_round["id"] == to_round["id"]:
            raise StoreError("当前选择没有可比较的较早版本。", 400, "no_earlier_round")
        key = self._key(to_round["digest"], from_round["digest"], kind)
        cached = self._cached_meta(key)
        if cached:
            return cached
        lock = self._lock_for(key)
        with lock:
            cached = self._cached_meta(key)
            if cached:
                return cached
            return self._build_uncached(pid, raw_project, from_round, to_round, kind, key)

    def _build_uncached(
        self,
        pid: str,
        project: dict[str, Any],
        from_round: dict[str, Any],
        to_round: dict[str, Any],
        kind: str,
        key: str,
    ) -> dict[str, Any]:
        latexmk = _command("latexmk") or _command("pdflatex")
        if not latexmk:
            raise StoreError("没有找到本机 TeX 环境（latexmk / pdflatex）。可安装 TeX Live 后重试；行内审阅不依赖 TeX。", 503, "tex_missing")
        latexdiff = _command("latexdiff")
        if kind == "diff" and not latexdiff:
            raise StoreError("没有找到 latexdiff。可安装 TeX Live 完整版后重试，行内审阅不受影响。", 503, "latexdiff_missing")

        work = self.store.work_dir / f"proof-{uuid.uuid4().hex[:12]}"
        src_dir = work / "src"
        old_dir = work / "old"
        new_root = self.store.snapshot_root(pid, to_round["id"])
        old_root = self.store.snapshot_root(pid, from_round["id"])
        main_file = project["main_file"]
        started = time.time()
        out_dir = self.cache / key
        tmp_out = self.cache / f".tmp-{key}-{uuid.uuid4().hex[:8]}"
        try:
            work.mkdir(parents=True, exist_ok=True)
            shutil.copytree(new_root, src_dir)
            target = main_file
            if kind == "diff":
                shutil.copytree(old_root, old_dir)
                rel = Path("_texproof_diff.tex")
                target = rel.as_posix()
                out_log = work / "latexdiff.err"
                diff_cmd = [
                    latexdiff or "latexdiff",
                    "--ignore-warnings",
                    "--graphics-markup=none",
                    "--flatten",
                    "--config=PICTUREENV=(?:(?:picture[\\w\\d*@]*)|(?:tikzpicture[\\w\\d*@]*)|(?:DIFnomarkup)|(?:table\\*?))",
                    str(old_dir / main_file),
                    str(src_dir / main_file),
                ]
                # latexdiff writes the diff document to stdout and diagnostics
                # to stderr.  Keep them separate so diagnostics never end up in
                # the TeX source.
                with (src_dir / target).open("wb") as out, out_log.open("wb") as err:
                    proc = subprocess.Popen(diff_cmd, cwd=str(src_dir), stdout=out, stderr=err)
                    try:
                        code = proc.wait(timeout=150)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        raise StoreError("latexdiff 生成对照稿超时。", 422, "latexdiff_timeout")
                if code != 0:
                    tail = "\n".join(self._tail_log(out_log, 16))
                    raise StoreError("latexdiff 生成对照稿失败。\n" + tail, 422, "latexdiff_failed")
                # Popen wrote stdout and stderr together; a failed run can
                # write diagnostics into the generated .tex file as comments.
                diff_out = src_dir / target
                if not diff_out.is_file() or diff_out.stat().st_size < 1000:
                    tail = "\n".join(self._tail_log(out_log, 16))
                    raise StoreError("latexdiff 没有生成有效的对照稿。\n" + tail, 422, "latexdiff_failed")

            compile_log = work / "compile.out"
            if latexmk and Path(latexmk).name.lower().startswith("latexmk"):
                cmd = [latexmk, "-pdf", "-interaction=nonstopmode", "-halt-on-error", "-silent", target]
                code, timeout_msg = self._run(cmd, src_dir, compile_log, timeout=240)
                pdf_candidate = src_dir / (Path(target).with_suffix(".pdf"))
            else:
                # Fallback for a TeX installation without latexmk.
                exe = latexmk or _command("pdflatex")
                assert exe
                code = 0
                timeout_msg = ""
                for pass_no in range(1, 4):
                    code, timeout_msg = self._run(
                        [exe, "-interaction=nonstopmode", "-halt-on-error", f"-jobname={Path(target).stem}", target],
                        src_dir,
                        work / f"pass{pass_no}.out",
                        timeout=120,
                    )
                    if code != 0:
                        break
                pdf_candidate = src_dir / (Path(target).with_suffix(".pdf"))
            if timeout_msg:
                raise StoreError(timeout_msg, 422, "compile_timeout")
            if code != 0 or not pdf_candidate.is_file():
                log_path = pdf_candidate.with_suffix(".log")
                detail = self._extract_error(log_path, compile_log)
                raise StoreError("LaTeX 编译失败。\n" + detail, 422, "compile_failed")

            # Publish only after a successful compile and page render.
            tmp_out.mkdir(parents=True, exist_ok=True)
            shutil.copy2(pdf_candidate, tmp_out / "proof.pdf")
            log_path = pdf_candidate.with_suffix(".log")
            warnings = self._warnings(log_path)
            page_count, pages, dims = self._render_pages(tmp_out / "proof.pdf", tmp_out, key)
            meta = {
                "ok": True,
                "key": key,
                "kind": kind,
                "page_count": page_count,
                "pages": pages,
                "pdf_url": f"/api/proofs/{key}/pdf",
                "warnings": warnings[:20],
                "warning_count": len(warnings),
                "compile_seconds": round(time.time() - started, 1),
                "from_round": self.store._public_round(from_round),
                "to_round": self.store._public_round(to_round),
                "cached": False,
                "engine": "latexmk" if latexmk and Path(latexmk).name.lower().startswith("latexmk") else "pdflatex",
                "latexdiff": kind == "diff",
            }
            (tmp_out / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
            if out_dir.exists():
                shutil.rmtree(out_dir, ignore_errors=True)
            os.replace(tmp_out, out_dir)
            return meta
        finally:
            shutil.rmtree(work, ignore_errors=True)
            shutil.rmtree(tmp_out, ignore_errors=True)

    def page_path(self, key: str, page: int) -> Path:
        if not re.fullmatch(r"[0-9a-f]{20,40}", key or "") or page < 1 or page > 500:
            raise StoreError("校样页面不存在。", 404, "proof_not_found")
        path = self.cache / key / "pages" / f"page-{page:03d}.jpg"
        if not path.is_file():
            raise StoreError("校样页面不存在。", 404, "proof_not_found")
        return path

    def pdf_path(self, key: str) -> Path:
        if not re.fullmatch(r"[0-9a-f]{20,40}", key or ""):
            raise StoreError("校样不存在。", 404, "proof_not_found")
        path = self.cache / key / "proof.pdf"
        if not path.is_file():
            raise StoreError("校样不存在。", 404, "proof_not_found")
        return path
