"""Small local HTTP server (Python standard library only)."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import mimetypes
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import traceback
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlsplit

from . import __version__
from . import ai as ai_service
from . import edits as edit_service
from .proofs import ProofService
from .review import _pdf_content_rect, build_review
from .store import Store, StoreError

MAX_BODY_BYTES = 300 * 1024 * 1024


def pick_folder_with_dialog(title: str = "选择论文文件夹", initial: str = "") -> str:
    """Ask the local OS for a folder path without exposing it to the browser."""
    script = (
        "import json,sys\n"
        "try:\n"
        " import tkinter as tk\n"
        " from tkinter import filedialog\n"
        " p=json.loads(sys.stdin.buffer.read().decode('utf-8'))\n"
        " r=tk.Tk(); r.withdraw()\n"
        " try: r.attributes('-topmost', True)\n"
        " except Exception: pass\n"
        " kw={'title': p.get('title') or '选择论文文件夹', 'mustexist': True}\n"
        " if p.get('initial'): kw['initialdir']=p['initial']\n"
        " path=filedialog.askdirectory(parent=r, **kw)\n"
        " r.destroy()\n"
        " if path: sys.stdout.buffer.write(path.encode('utf-8'))\n"
        "except Exception as e:\n"
        " sys.stderr.buffer.write(str(e).encode('utf-8'))\n"
        " sys.exit(1)\n"
    )
    kwargs: dict[str, Any] = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        completed = subprocess.run(
            [sys.executable, "-c", script],
            input=json.dumps({"title": title, "initial": initial if initial and Path(initial).is_dir() else ""}),
            text=True,
            encoding="utf-8",
            capture_output=True,
            timeout=300,
            **kwargs,
        )
    except Exception as exc:
        raise StoreError(f"无法打开系统文件夹选择器：{exc}", 500, "folder_picker_failed") from exc
    if completed.returncode != 0:
        detail = (completed.stderr or "").strip()[:300]
        raise StoreError(f"无法打开系统文件夹选择器：{detail or '对话框不可用'}", 500, "folder_picker_failed")
    return (completed.stdout or "").strip()


def _json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


class ReviewHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr: tuple[str, int], store: Store, proofs: ProofService, static_dir: Path):
        super().__init__(addr, ReviewRequestHandler)
        self.store = store
        self.proofs = proofs
        self.static_dir = static_dir


class ReviewRequestHandler(BaseHTTPRequestHandler):
    server: ReviewHTTPServer
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        # Keep console output short; useful request lines only.
        if "/api/" in (self.path or "") or self.command != "GET":
            sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))

    # ---------------------------------------------------------------- helpers
    def _send(self, status: int, body: bytes, content_type: str, extra: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_json(self, obj: Any, status: int = 200) -> None:
        self._send(status, _json_bytes(obj), "application/json; charset=utf-8", {"Cache-Control": "no-store"})

    def send_error_json(self, status: int, code: str, message: str, extra: dict[str, Any] | None = None) -> None:
        payload: dict[str, Any] = {"error": {"code": code, "message": message}}
        if extra:
            payload["error"].update(extra)
        self.send_json(payload, status)

    def read_json(self) -> dict[str, Any]:
        length_text = self.headers.get("Content-Length")
        if length_text is None:
            raise StoreError("请求缺少 Content-Length。", 411, "length_required")
        try:
            length = int(length_text)
        except ValueError:
            raise StoreError("Content-Length 无效。", 400, "bad_request")
        if length < 0 or length > MAX_BODY_BYTES:
            raise StoreError("上传内容过大（上限约 200 MB 的论文文件夹）。", 413, "payload_too_large")
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise StoreError("请求 JSON 无法解析。", 400, "bad_json") from exc
        if not isinstance(data, dict):
            raise StoreError("请求格式无效。", 400, "bad_json")
        return data

    @staticmethod
    def decode_upload(files_input: Any) -> dict[str, bytes]:
        if not isinstance(files_input, list) or not files_input:
            raise StoreError("没有收到文件。")
        if len(files_input) > 5000:
            raise StoreError("文件数量过多。")
        files: dict[str, bytes] = {}
        total = 0
        for item in files_input:
            if not isinstance(item, dict):
                raise StoreError("文件列表格式无效。")
            path = item.get("path")
            data_b64 = item.get("data")
            if not isinstance(path, str) or not isinstance(data_b64, str):
                raise StoreError("文件项缺少 path 或 data。")
            try:
                data = base64.b64decode(data_b64, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise StoreError(f"文件内容无法解码：{path[:100]}") from exc
            total += len(data)
            if total > 200 * 1024 * 1024:
                raise StoreError("文件总大小超过 200 MB，请只选择论文项目目录。", 413, "payload_too_large")
            files[path] = data
        return files

    def _resolve_static(self, rel: str) -> Path | None:
        root = self.server.static_dir.resolve()
        rel = unquote(rel).lstrip("/")
        try:
            p = (root / rel).resolve()
            p.relative_to(root)
        except Exception:
            return None
        return p if p.is_file() else None

    # -------------------------------------------------------------------- GET
    def do_GET(self) -> None:
        try:
            self._handle_get()
        except BrokenPipeError:
            pass
        except StoreError as exc:
            self.send_error_json(exc.status, exc.code, exc.message)
        except Exception as exc:
            traceback.print_exc()
            self.send_error_json(500, "internal_error", f"服务器内部错误：{exc}")

    def do_HEAD(self) -> None:
        self.do_GET()

    def _handle_get(self) -> None:
        parsed = urlsplit(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        store = self.server.store

        if path == "/" or path == "/index.html":
            self._serve_static_file("index.html", cache_control="no-cache")
            return
        if path == "/favicon.ico":
            self._serve_static_file("favicon.svg", "image/svg+xml", "public, max-age=86400")
            return
        if path.startswith("/static/"):
            rel = path[len("/static/") :]
            cache = "public, max-age=86400" if "/vendor/" in f"/{rel}" else "no-cache"
            self._serve_static_file(rel, cache_control=cache)
            return

        if path == "/api/state":
            self.send_json(
                {
                    "app": {"name": "TexProof", "version": __version__},
                    "projects": store.list_projects(),
                    "capabilities": {
                        "tex": bool(shutil.which("latexmk") or shutil.which("pdflatex")),
                        "latexdiff": bool(shutil.which("latexdiff")),
                        "pymupdf": _has_pymupdf(),
                    },
                }
            )
            return

        if path == "/api/ai/settings":
            self.send_json(store.get_ai_settings_public())
            return

        if path == "/api/preferences":
            self.send_json(store.get_preferences())
            return

        m = re.fullmatch(r"/api/projects/(p-[0-9a-f]+)/ai/card", path)
        if m:
            self.send_json(ai_service.ai_card_public(store, m.group(1)))
            return

        m = re.fullmatch(r"/api/projects/(p-[0-9a-f]+)", path)
        if m:
            self.send_json({"project": store.get_project(m.group(1))})
            return

        m = re.fullmatch(r"/api/projects/(p-[0-9a-f]+)/rounds/(r-[0-9a-f]+)/review", path)
        if m:
            scope = (query.get("scope") or ["previous"])[0]
            self.send_json(build_review(store, m.group(1), m.group(2), scope))
            return

        m = re.fullmatch(r"/api/projects/(p-[0-9a-f]+)/rounds/(r-[0-9a-f]+)/source", path)
        if m:
            self.send_json(store.get_main_source(m.group(1), m.group(2)))
            return

        m = re.fullmatch(r"/api/projects/(p-[0-9a-f]+)/rounds/(r-[0-9a-f]+)/file", path)
        if m:
            self._serve_snapshot_file(m.group(1), m.group(2), (query.get("path") or [""])[0], query)
            return

        m = re.fullmatch(r"/api/projects/(p-[0-9a-f]+)/rounds/(r-[0-9a-f]+)/download/(zip|main)", path)
        if m:
            self._download_snapshot(m.group(1), m.group(2), m.group(3))
            return

        m = re.fullmatch(r"/api/proofs/([0-9a-f]{20,40})/pdf", path)
        if m:
            p = self.server.proofs.pdf_path(m.group(1))
            data = p.read_bytes()
            self._send(
                200,
                data,
                "application/pdf",
                {
                    "Cache-Control": "public, max-age=31536000, immutable",
                    "Content-Disposition": 'inline; filename="texproof-proof.pdf"',
                },
            )
            return

        m = re.fullmatch(r"/api/proofs/([0-9a-f]{20,40})/pages/([0-9]{1,3})", path)
        if m:
            p = self.server.proofs.page_path(m.group(1), int(m.group(2)))
            self._send(
                200,
                p.read_bytes(),
                "image/jpeg",
                {"Cache-Control": "public, max-age=31536000, immutable"},
            )
            return

        self.send_error_json(404, "not_found", "没有这个页面。")

    def _serve_static_file(self, rel: str, content_type: str | None = None, cache_control: str = "no-cache") -> None:
        p = self._resolve_static(rel)
        if not p:
            self.send_error_json(404, "not_found", "静态文件不存在。")
            return
        if content_type is None:
            content_type = mimetypes.guess_type(str(p))[0] or "application/octet-stream"
            if p.suffix == ".js":
                content_type = "text/javascript; charset=utf-8"
            elif p.suffix == ".css":
                content_type = "text/css; charset=utf-8"
            elif p.suffix == ".html":
                content_type = "text/html; charset=utf-8"
            elif p.suffix == ".svg":
                content_type = "image/svg+xml"
        self._send(200, p.read_bytes(), content_type, {"Cache-Control": cache_control})

    def _serve_snapshot_file(self, pid: str, rid: str, rel: str, query: dict[str, list[str]]) -> None:
        store = self.server.store
        path = store.resolve_snapshot_file(pid, rid, rel)
        if not path:
            self.send_error_json(404, "file_not_found", "文件不存在。")
            return
        preview = (query.get("preview") or ["0"])[0] in ("1", "true", "yes")
        if preview and path.suffix.lower() == ".pdf":
            data = self._pdf_thumbnail(pid, rid, rel, path)
            self._send(200, data, "image/jpeg", {"Cache-Control": "public, max-age=31536000, immutable"})
            return
        media = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        if media.startswith("text/"):
            media += "; charset=utf-8"
        if path.suffix.lower() == ".svg":
            media = "image/svg+xml"
        extra = {"Cache-Control": "no-cache"}
        if (query.get("download") or ["0"])[0] in ("1", "true"):
            extra["Content-Disposition"] = f'attachment; filename="{quote(path.name)}"'
        self._send(200, path.read_bytes(), media, extra)

    def _pdf_thumbnail(self, pid: str, rid: str, rel: str, path: Path) -> bytes:
        _, round_ = self.server.store.get_round(pid, rid)
        key = hashlib.sha256((round_["digest"] + "|" + rel).encode("utf-8")).hexdigest()[:28]
        thumbs = self.server.store.cache_dir / "thumbs"
        thumbs.mkdir(parents=True, exist_ok=True)
        out = thumbs / f"{key}.jpg"
        if out.is_file():
            return out.read_bytes()
        try:
            import fitz
        except Exception as exc:
            raise StoreError("缺少 PyMuPDF，无法把 PDF 图转为预览。", 500, "missing_pymupdf") from exc
        try:
            doc = fitz.open(str(path))
            try:
                page = doc.load_page(0)
                rect = _pdf_content_rect(page)
                scale = min(8.0, max(1.0, 1600.0 / max(1.0, rect.width)))
                pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), clip=rect, alpha=False)
                data = pix.tobytes("jpeg", jpg_quality=90)
            finally:
                doc.close()
        except Exception as exc:
            raise StoreError(f"PDF 图预览失败：{exc}", 422, "preview_failed") from exc
        out.write_bytes(data)
        return data

    def _download_snapshot(self, pid: str, rid: str, what: str) -> None:
        project, round_ = self.server.store.get_round(pid, rid)
        if what == "zip":
            path = self.server.store.snapshot_zip(pid, rid)
            label = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", round_["label"])[:30]
            filename = f"paper_{label or round_['id']}.zip"
            self._send(
                200,
                path.read_bytes(),
                "application/zip",
                {"Content-Disposition": f'attachment; filename="texproof-snapshot.zip"; filename*=UTF-8\'\'{quote(filename)}'},
            )
        else:
            root = self.server.store.snapshot_root(pid, rid)
            main = root / project["main_file"]
            data = main.read_bytes()
            filename = f"paper_{round_['seq']}.tex"
            self._send(
                200,
                data,
                "text/plain; charset=utf-8",
                {"Content-Disposition": f'attachment; filename="{filename}"'},
            )

    # ------------------------------------------------------------------- POST
    def do_POST(self) -> None:
        try:
            self._handle_post()
        except BrokenPipeError:
            pass
        except StoreError as exc:
            self.send_error_json(exc.status, exc.code, exc.message)
        except Exception as exc:
            traceback.print_exc()
            self.send_error_json(500, "internal_error", f"服务器内部错误：{exc}")

    def _handle_post(self) -> None:
        parsed = urlsplit(self.path)
        path = parsed.path
        store = self.server.store

        if path == "/api/fs/pick-folder":
            data = self.read_json()
            title = data.get("title") if isinstance(data.get("title"), str) else "选择论文文件夹"
            initial = data.get("initial") if isinstance(data.get("initial"), str) else ""
            self.send_json({"path": pick_folder_with_dialog(title, initial)})
            return

        if path == "/api/projects/from-folder":
            data = self.read_json()
            folder = data.get("folder")
            if not isinstance(folder, str) or not folder.strip():
                raise StoreError("请选择项目文件夹。", 400, "invalid_project_folder")
            title = data.get("title") if isinstance(data.get("title"), str) else ""
            original_folder = data.get("original_folder") if isinstance(data.get("original_folder"), str) else ""
            same_as_project = data.get("original_is_project")
            if same_as_project is None:
                same_as_project = not original_folder.strip()
            if not same_as_project and not original_folder.strip():
                raise StoreError("请指定原稿文件夹，或勾选「项目文件夹就是原稿文件夹」。", 400, "invalid_original_folder")
            project, created = store.create_project_from_folder(
                folder,
                original_folder=None if same_as_project else original_folder,
                title=title,
            )
            card_update = (
                ai_service.card_after_project_created(store, project["id"])
                if created
                else {"status": "skipped", "reason": "already_exists"}
            )
            self.send_json(
                {"project": store.get_project(project["id"]), "created": created, "card_update": card_update},
                201 if created else 200,
            )
            return

        if path == "/api/projects":
            data = self.read_json()
            files = self.decode_upload(data.get("files"))
            title = data.get("title") if isinstance(data.get("title"), str) else ""
            revised_input = data.get("revised_files")
            if revised_input is not None:
                revised_files = self.decode_upload(revised_input)
                label = data.get("revision_label") if isinstance(data.get("revision_label"), str) else ""
                note = data.get("revision_note") if isinstance(data.get("revision_note"), str) else ""
                project = store.create_project_with_revision(
                    title, files, revised_files, label=label, note=note
                )
            else:
                project = store.create_project(title, files)
            self.send_json({"project": project}, 201)
            return

        if path == "/api/ai/settings/test":
            data = self.read_json()
            self.send_json(ai_service.test_ai_connection(store, data))
            return

        m = re.fullmatch(r"/api/projects/(p-[0-9a-f]+)/ai/card/refresh", path)
        if m:
            self.read_json()
            self.send_json(ai_service.refresh_paper_card(store, m.group(1)))
            return

        m = re.fullmatch(r"/api/projects/(p-[0-9a-f]+)/ai/suggest", path)
        if m:
            self.send_json(ai_service.suggest(store, m.group(1), self.read_json()))
            return

        m = re.fullmatch(r"/api/projects/(p-[0-9a-f]+)/ai/apply", path)
        if m:
            result = ai_service.apply_suggestion(store, m.group(1), self.read_json())
            if result.get("created_copy"):
                result["card_update"] = ai_service.schedule_card_after_new_version(store, m.group(1))
            self.send_json(result)
            return

        m = re.fullmatch(r"/api/projects/(p-[0-9a-f]+)/edits/delete-word", path)
        if m:
            result = edit_service.delete_word(store, m.group(1), self.read_json())
            if result.get("created_copy"):
                result["card_update"] = ai_service.schedule_card_after_new_version(store, m.group(1))
            self.send_json(result)
            return

        m = re.fullmatch(r"/api/projects/(p-[0-9a-f]+)/edits/revert/options", path)
        if m:
            self.send_json(edit_service.revert_options(store, m.group(1), self.read_json()))
            return

        m = re.fullmatch(r"/api/projects/(p-[0-9a-f]+)/edits/revert", path)
        if m:
            result = edit_service.revert_to_round(store, m.group(1), self.read_json())
            if result.get("created_copy"):
                result["card_update"] = ai_service.schedule_card_after_new_version(store, m.group(1))
            self.send_json(result)
            return

        m = re.fullmatch(r"/api/projects/(p-[0-9a-f]+)/revisions/from-folder", path)
        if m:
            data = self.read_json()
            folder = data.get("folder")
            if not isinstance(folder, str) or not folder.strip():
                raise StoreError("请选择修改稿文件夹。", 400, "invalid_revision_folder")
            label = data.get("label") if isinstance(data.get("label"), str) else ""
            note = data.get("note") if isinstance(data.get("note"), str) else ""
            project = store.add_revision_from_folder(m.group(1), folder, label=label, note=note)
            card_update = ai_service.card_after_new_version(store, m.group(1))
            self.send_json({"project": store.get_project(m.group(1)) or project, "card_update": card_update}, 201)
            return

        m = re.fullmatch(r"/api/projects/(p-[0-9a-f]+)/archive", path)
        if m:
            data = self.read_json()
            archived = data.get("archived", True)
            if not isinstance(archived, bool):
                raise StoreError("归档状态必须是布尔值。", 400, "invalid_archive_state")
            self.send_json({"project": store.set_project_archived(m.group(1), archived)})
            return

        m = re.fullmatch(r"/api/projects/(p-[0-9a-f]+)/revisions", path)
        if m:
            data = self.read_json()
            files = self.decode_upload(data.get("files"))
            label = data.get("label") if isinstance(data.get("label"), str) else ""
            note = data.get("note") if isinstance(data.get("note"), str) else ""
            project = store.add_revision(m.group(1), files, label=label, note=note)
            self.send_json({"project": project}, 201)
            return

        m = re.fullmatch(r"/api/projects/(p-[0-9a-f]+)/revisions/copy", path)
        if m:
            data = self.read_json()
            label = data.get("label") if isinstance(data.get("label"), str) else ""
            project = store.clone_latest_revision(m.group(1), label=label)
            card_update = ai_service.card_after_new_version(store, m.group(1))
            self.send_json({"project": store.get_project(m.group(1)) or project, "card_update": card_update}, 201)
            return

        m = re.fullmatch(r"/api/projects/(p-[0-9a-f]+)/rounds/(r-[0-9a-f]+)/proof", path)
        if m:
            data = self.read_json()
            kind = data.get("kind") if isinstance(data.get("kind"), str) else "current"
            scope = data.get("scope") if isinstance(data.get("scope"), str) else "previous"
            meta = self.server.proofs.build(m.group(1), m.group(2), scope, kind)
            self.send_json(meta)
            return

        self.send_error_json(404, "not_found", "接口不存在。")

    def do_PUT(self) -> None:
        try:
            self._handle_put()
        except BrokenPipeError:
            pass
        except StoreError as exc:
            self.send_error_json(exc.status, exc.code, exc.message)
        except Exception as exc:
            traceback.print_exc()
            self.send_error_json(500, "internal_error", f"服务器内部错误：{exc}")

    def _handle_put(self) -> None:
        parsed = urlsplit(self.path)
        if parsed.path == "/api/preferences":
            data = self.read_json()
            self.send_json(self.server.store.save_preferences(data))
            return
        if parsed.path == "/api/ai/settings":
            data = self.read_json()
            self.send_json(self.server.store.save_ai_settings(data))
            return
        m = re.fullmatch(r"/api/projects/(p-[0-9a-f]+)/rounds/(r-[0-9a-f]+)/meta", parsed.path)
        if m:
            data = self.read_json()
            label = data.get("label")
            note = data.get("note", "")
            if not isinstance(label, str) or not isinstance(note, str):
                raise StoreError("本轮标题和备注必须是文本。", 400, "invalid_round_meta")
            project = self.server.store.update_round_meta(m.group(1), m.group(2), label=label, note=note)
            self.send_json({"project": project})
            return
        m = re.fullmatch(r"/api/projects/(p-[0-9a-f]+)/rounds/(r-[0-9a-f]+)/source", parsed.path)
        if not m:
            self.send_error_json(404, "not_found", "接口不存在。")
            return
        data = self.read_json()
        text = data.get("text")
        if not isinstance(text, str):
            raise StoreError("缺少要保存的源码文本。", 400, "invalid_source")
        result = self.server.store.save_main_source(m.group(1), m.group(2), text)
        self.send_json(result)

    def do_DELETE(self) -> None:
        try:
            parsed = urlsplit(self.path)
            m = re.fullmatch(r"/api/projects/(p-[0-9a-f]+)/rounds/(r-[0-9a-f]+)", parsed.path)
            if not m:
                self.send_error_json(404, "not_found", "接口不存在。")
                return
            project = self.server.store.delete_latest_working_copy(m.group(1), m.group(2))
            self.send_json({"ok": True, "project": project, "deleted_round_id": m.group(2)})
        except BrokenPipeError:
            pass
        except StoreError as exc:
            self.send_error_json(exc.status, exc.code, exc.message)
        except Exception as exc:
            traceback.print_exc()
            self.send_error_json(500, "internal_error", f"服务器内部错误：{exc}")


def _has_pymupdf() -> bool:
    try:
        import fitz  # noqa: F401

        return True
    except Exception:
        return False


def make_server(host: str, port: int, store: Store, static_dir: Path | None = None) -> ReviewHTTPServer:
    static_dir = static_dir or (Path(__file__).parent / "static")
    proofs = ProofService(store)
    return ReviewHTTPServer((host, port), store, proofs, static_dir)


def run_server(
    *,
    project_root: Path,
    data_dir: Path,
    host: str = "127.0.0.1",
    port: int = 8765,
    sample_dir: Path | None = None,
    open_browser: bool = True,
) -> int:
    static_dir = Path(__file__).parent / "static"
    if not (static_dir / "index.html").is_file():
        print("找不到前端资源 static/index.html。", file=sys.stderr)
        return 2
    store = Store(data_dir, sample_dir)
    server = None
    last_error: Exception | None = None
    for candidate in range(port, port + 20):
        try:
            server = make_server(host, candidate, store, static_dir)
            break
        except OSError as exc:
            last_error = exc
    if server is None:
        print(f"无法绑定本地端口 {port}–{port + 19}：{last_error}", file=sys.stderr)
        return 1
    actual_port = server.server_address[1]
    display_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    url = f"http://{display_host}:{actual_port}"
    print("")
    print("  TexProof · LaTeX 论文修订审阅台")
    print("  " + "─" * 44)
    print(f"  已启动：{url}")
    print(f"  全局配置与项目登记：{store.data_dir}")
    print("  项目快照：各论文项目文件夹中的 .texproof 隐藏目录")
    print("  按 Ctrl+C 停止服务")
    print("")
    sys.stdout.flush()
    if open_browser:
        try:
            import webbrowser

            threading.Timer(0.45, lambda: webbrowser.open(url)).start()
        except Exception:
            pass
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        print("\n正在停止 TexProof…")
    finally:
        server.server_close()
    return 0
