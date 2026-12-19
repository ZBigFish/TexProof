from __future__ import annotations

import json
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import tempfile
import threading
import time
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from texproof import ai
from texproof.server import make_server
from texproof.store import Store, StoreError


def article(body: str) -> str:
    return (
        "\\documentclass{article}\n"
        "\\title{A Small AI Paper}\n"
        "\\begin{document}\n\\maketitle\n"
        + body
        + "\n\\end{document}\n"
    )


class FakeOpenAI:
    """A tiny deterministic OpenAI-compatible endpoint for tests."""

    def __init__(self):
        self.calls: list[dict] = []
        self.word_generation = 0
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length) or b"{}")
                owner.calls.append(body)
                messages = body.get("messages", [])
                system = " ".join(str(m.get("content", "")) for m in messages if m.get("role") == "system")
                user = "\n".join(str(m.get("content", "")) for m in messages if m.get("role") == "user")
                if "connection test" in system:
                    content = "OK"
                elif "[TASK: PAPER_CARD]" in user:
                    content = json.dumps(
                        {
                            "field": "Efficient neural sequence modeling",
                            "research_problem": "Reduce inference cost without retraining.",
                            "approach": "Structured templates for small reading groups.",
                            "contributions": ["A structured note template", "Synthetic evaluation"],
                            "style": "Concise academic English; consistent terminology.",
                            "key_terms": ["reading group", "note template"],
                            "protect": ["A Small AI Paper"],
                        }
                    )
                elif "[TASK: WORD_CANDIDATES]" in user:
                    owner.word_generation += 1
                    words = (
                        ["Clear", "Precise", "Distinct", "Specific", "Exact", "Careful"]
                        if owner.word_generation == 1
                        else ["Fresh", "Novel", "Robust", "Elegant", "Simple", "Suitable"]
                    )
                    content = json.dumps(
                        {"candidates": [{"word": word, "note": "候选"} for word in words]},
                        ensure_ascii=False,
                    )
                elif "[CURRENT SUGGESTION" in user:
                    content = json.dumps({"replacement": "Shorter polished sentence.", "summary": "继续缩短"})
                elif "[TASK: SENTENCE]" in user:
                    content = json.dumps({"replacement": "Polished sentence.", "summary": "润色句子"})
                elif "[TASK: PARAGRAPH]" in user:
                    content = json.dumps({"replacement": "Polished paragraph.", "summary": "润色段落"})
                elif "[TASK: CUSTOM]" in user:
                    content = json.dumps({"replacement": "Combined custom text.", "summary": "按提示合并"})
                else:
                    content = "OK"
                response = {
                    "id": "mock-1",
                    "model": body.get("model", "mock"),
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 20},
                }
                raw = json.dumps(response, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *_args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)

    def tasks(self) -> list[str]:
        out = []
        for body in self.calls:
            user = "\n".join(m.get("content", "") for m in body.get("messages", []) if m.get("role") == "user")
            if "[TASK: PAPER_CARD]" in user:
                out.append("card")
            elif "[TASK: WORD_CANDIDATES]" in user:
                out.append("word")
            elif "[CURRENT SUGGESTION" in user:
                out.append("refine")
            elif "[TASK: SENTENCE]" in user:
                out.append("sentence")
            elif "[TASK: PARAGRAPH]" in user:
                out.append("paragraph")
            elif "[TASK: CUSTOM]" in user:
                out.append("custom")
            else:
                out.append("other")
        return out


class AIUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="texproof-ai-test-"))
        self.store = Store(self.tmp / "data", None)
        self.body = (
            "\\begin{abstract}\nWe study a small problem. This method works well.\n\\end{abstract}\n"
            "\\section{Introduction}\n"
            "This is the first paragraph with a cited claim \\cite{a}. It explains things. This is the second sentence.\n"
            "The next part introduces a formula:\n"
            "\\begin{equation}\nx = y\n\\end{equation}\n"
            "Second paragraph follows here. It has another sentence.\n\n"
            "Third paragraph is adjacent to the second. It closes the section.\n"
            "\\begin{itemize}\n\\item We propose a fast method.\n\\end{itemize}\n"
        )
        self.project = self.store.create_project("AI Test", {"main.tex": article(self.body).encode("utf-8")})
        self.pid = self.project["id"]
        self.rid = self.project["rounds"][-1]["id"]

    def tearDown(self):
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    def _units(self, rid: str | None = None):
        text, _, round_ = self.store.get_main_source_normalized(self.pid, rid or self.rid)
        doc = self.store.get_analysis(self.pid, round_)
        return text, ai._editable_units(doc, text)

    def _token(self, units, unit_text_start: str, word: str):
        unit = next(u for u in units if u["text"].startswith(unit_text_start))
        token = next(t for t in unit["tokens"] if t.get("k") == "w" and t["v"] == word)
        return unit, token

    def test_settings_are_validated_and_key_is_not_public(self):
        self.assertFalse(self.store.get_ai_settings_public()["configured"])
        with self.assertRaises(StoreError):
            self.store.save_ai_settings({"base_url": "ftp://example.com", "model": "m", "api_key": "k", "reasoning_effort": "high"})
        with self.assertRaises(StoreError):
            self.store.save_ai_settings({"base_url": "http://example.com", "model": "m", "api_key": "k", "reasoning_effort": "high"})
        with self.assertRaises(StoreError):
            self.store.save_ai_settings({"base_url": "https://example.com", "model": "m", "api_key": "k", "reasoning_effort": "unknown"})
        pub = self.store.save_ai_settings(
            {"base_url": "https://example.com/v1/", "model": "deepseek-flash", "api_key": "sk-secret-key-123456", "reasoning_effort": "medium"}
        )
        self.assertTrue(pub["configured"])
        self.assertTrue(pub["has_api_key"])
        self.assertEqual(pub["api_key_hint"], "…3456")
        self.assertNotIn("api_key", pub)
        self.assertEqual(pub["base_url"], "https://example.com/v1")
        self.assertEqual(self.store.get_ai_settings_private()["api_key"], "sk-secret-key-123456")
        # Leaving the key field blank keeps the stored key.
        pub = self.store.save_ai_settings({"base_url": "https://example.com/v1", "model": "deepseek-flash", "api_key": "", "reasoning_effort": "high"})
        self.assertEqual(self.store.get_ai_settings_private()["api_key"], "sk-secret-key-123456")
        self.assertTrue(pub["has_api_key"])
        pub = self.store.save_ai_settings({"base_url": "https://example.com/v1", "model": "deepseek-flash", "api_key": "", "reasoning_effort": "high", "clear_api_key": True})
        self.assertFalse(pub["configured"])
        self.assertFalse(pub["has_api_key"])

    def test_anthropic_messages_protocol_request(self):
        seen: list[dict] = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length) or b"{}")
                seen.append(
                    {
                        "path": self.path,
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                        "body": body,
                    }
                )
                content = json.dumps(
                    {
                        "id": "msg_1",
                        "type": "message",
                        "role": "assistant",
                        "model": body.get("model"),
                        "content": [
                            {"type": "thinking", "thinking": "not returned to the caller"},
                            {"type": "text", "text": "OK"},
                        ],
                        "usage": {"input_tokens": 10, "output_tokens": 2},
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)

            def log_message(self, *_args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_address[1]}/anthropic"
            client = ai.AIClient(
                {"protocol": "anthropic", "base_url": base, "api_key": "sk-official-test", "model": "deepseek-flash", "reasoning_effort": "high"}
            )
            reply = client.chat(
                [{"role": "system", "content": "system prompt"}, {"role": "user", "content": "hello"}],
                max_tokens=123,
            )
            self.assertEqual(reply["content"], "OK")
            self.assertEqual(seen[-1]["path"], "/anthropic/v1/messages")
            headers = seen[-1]["headers"]
            self.assertEqual(headers.get("x-api-key"), "sk-official-test")
            self.assertNotIn("authorization", headers)
            self.assertTrue(headers.get("anthropic-version"))
            body = seen[-1]["body"]
            self.assertEqual(body["model"], "deepseek-flash")
            self.assertEqual(body["system"], "system prompt")
            self.assertEqual(body["messages"], [{"role": "user", "content": "hello"}])
            self.assertEqual(body["output_config"], {"effort": "high"})
            self.assertEqual(body["max_tokens"], 123)
            self.assertNotIn("reasoning_effort", body)
            self.assertFalse(body["stream"])
            # "off" is represented as disabled thinking, not output_config.
            client.settings["reasoning_effort"] = "off"
            client.chat([{"role": "user", "content": "hello"}])
            self.assertEqual(seen[-1]["body"].get("thinking"), {"type": "disabled"})
            self.assertNotIn("output_config", seen[-1]["body"])
            before = len(seen)
            client.settings["reasoning_effort"] = "medium"
            with self.assertRaises(ai.AIError) as ctx:
                client.chat([{"role": "user", "content": "hello"}])
            self.assertEqual(ctx.exception.code, "ai_unsupported_effort")
            self.assertEqual(len(seen), before)
            self.assertEqual(ai._endpoint_url("https://api.deepseek.com/anthropic", "anthropic"), "https://api.deepseek.com/anthropic/v1/messages")
            self.assertEqual(ai._endpoint_url("https://example.test/v1", "anthropic"), "https://example.test/v1/messages")
            self.assertEqual(ai._endpoint_url("https://example.test/v1/", "openai"), "https://example.test/v1/chat/completions")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_usage_normalization_and_official_deepseek_pricing(self):
        settings = {
            "protocol": "openai",
            "base_url": "https://api.deepseek.com",
            "model": "deepseek-flash",
            "reasoning_effort": "high",
        }
        raw = {
            "prompt_tokens": 1_000_000,
            "completion_tokens": 100_000,
            "total_tokens": 1_100_000,
            "prompt_cache_hit_tokens": 400_000,
            "prompt_cache_miss_tokens": 600_000,
        }
        peak = ai._normalize_usage(raw, protocol="openai", settings=settings, served_model="deepseek-flash", at=datetime(2026, 12, 18, 2, 0, tzinfo=timezone.utc))
        self.assertTrue(peak["peak"])
        self.assertTrue(peak["priced"])
        self.assertEqual(peak["prompt_tokens"], 1_000_000)
        self.assertEqual(peak["cache_hit_tokens"], 400_000)
        self.assertEqual(peak["cache_miss_tokens"], 600_000)
        self.assertAlmostEqual(peak["cost_cny"], 2.016, places=9)
        # 12:00 Beijing is already off-peak; weekends and statutory holidays
        # are off-peak all day.
        for at in (
            datetime(2026, 12, 18, 4, 0, tzinfo=timezone.utc),
            datetime(2026, 12, 19, 2, 0, tzinfo=timezone.utc),
            datetime(2026, 10, 1, 2, 0, tzinfo=timezone.utc),
        ):
            off = ai._normalize_usage(raw, protocol="openai", settings=settings, served_model="deepseek-flash", at=at)
            self.assertFalse(off["peak"])
            self.assertAlmostEqual(off["cost_cny"], 1.008, places=9)
        # 2027 holiday calendar: 2027-05-04 is part of the Labour Day break.
        holiday_2027 = ai._normalize_usage(
            raw, protocol="openai", settings=settings, served_model="deepseek-flash",
            at=datetime(2027, 5, 4, 2, 0, tzinfo=timezone.utc),
        )
        self.assertFalse(holiday_2027["peak"])
        # Pro price family, peak.
        pro_settings = dict(settings, model="deepseek-v4-pro")
        pro = ai._normalize_usage(raw, protocol="openai", settings=pro_settings, served_model="deepseek-v4-pro", at=datetime(2026, 12, 18, 6, 0, tzinfo=timezone.utc))
        self.assertEqual(pro["price_family"], "pro")
        self.assertAlmostEqual(pro["cost_cny"], 8.22, places=9)
        # OpenAI nested cache details and an unreported-cache conservative estimate.
        nested = ai._normalize_usage(
            {"prompt_tokens": 1000, "completion_tokens": 100, "prompt_tokens_details": {"cached_tokens": 200}},
            protocol="openai", settings=settings, served_model="deepseek-flash",
            at=datetime(2026, 12, 18, 2, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(nested["cache_hit_tokens"], 200)
        self.assertEqual(nested["cache_miss_tokens"], 800)
        no_cache = ai._normalize_usage(
            {"prompt_tokens": 1000, "completion_tokens": 100},
            protocol="openai", settings=settings, served_model="deepseek-flash",
            at=datetime(2026, 12, 18, 2, 0, tzinfo=timezone.utc),
        )
        self.assertTrue(no_cache["cache_assumed_miss"])
        self.assertAlmostEqual(no_cache["cost_cny"], 0.0028, places=9)
        # Anthropic input_tokens is the remainder after cache reads/creations.
        anthropic = ai._normalize_usage(
            {"input_tokens": 200, "cache_read_input_tokens": 300, "cache_creation_input_tokens": 50, "output_tokens": 20},
            protocol="anthropic", settings=settings, served_model="deepseek-flash",
            at=datetime(2026, 12, 18, 2, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(anthropic["prompt_tokens"], 550)
        self.assertEqual(anthropic["completion_tokens"], 20)
        self.assertEqual(anthropic["total_tokens"], 570)
        self.assertEqual(anthropic["cache_hit_tokens"], 300)
        self.assertEqual(anthropic["cache_miss_tokens"], 250)
        # Non-official endpoints, unknown models, and missing usage never
        # invent a price.
        non_official = ai._normalize_usage(
            raw, protocol="openai",
            settings=dict(settings, base_url="https://gateway.example.com/v1"),
            served_model="deepseek-flash",
            at=datetime(2026, 12, 18, 2, 0, tzinfo=timezone.utc),
        )
        self.assertFalse(non_official["priced"])
        self.assertIsNone(non_official["cost_cny"])
        self.assertEqual(non_official["pricing_reason"], "non_official_endpoint")
        other = ai._normalize_usage(
            raw, protocol="openai", settings=dict(settings, model="gpt-6-astra"), served_model="gpt-6-astra",
            at=datetime(2026, 12, 18, 2, 0, tzinfo=timezone.utc),
        )
        self.assertFalse(other["priced"])
        self.assertEqual(other["pricing_reason"], "unknown_model")
        missing = ai._normalize_usage({}, protocol="openai", settings=settings, served_model="deepseek-flash")
        self.assertFalse(missing["priced"])
        self.assertEqual(missing["pricing_reason"], "usage_not_reported")

    def test_auto_card_create_and_version_interval(self):
        fake = FakeOpenAI()
        self.addCleanup(fake.close)
        self.store.save_ai_settings(
            {"base_url": fake.base_url, "api_key": "sk-auto-card-123456", "model": "mock-flash", "reasoning_effort": "medium"}
        )
        self.assertEqual(ai.card_after_new_version(self.store, self.pid)["reason"], "no_card")
        self.store.save_preferences({"auto_card_on_create": True, "card_update_interval": 1})
        project = self.store.create_project("Auto Card", {"main.tex": article(self.body).encode("utf-8")})
        pid = project["id"]
        result = ai.card_after_project_created(self.store, pid)
        self.assertEqual(result["status"], "generated")
        payload = self.store.get_ai_card(pid)
        self.assertIsNotNone(payload)
        self.assertEqual(payload["generated_round_seq"], 0)
        self.assertEqual(payload["source_digest"], project["rounds"][0]["digest"])
        card_calls = fake.tasks().count("card")
        self.assertEqual(card_calls, 1)
        # A changed new version reaches the default interval of one version.
        changed = article(self.body.replace("This is the first paragraph", "This is a freshly changed first paragraph"))
        project = self.store.add_revision(pid, {"main.tex": changed.encode("utf-8")})
        result = ai.card_after_new_version(self.store, pid)
        self.assertEqual(result["status"], "generated")
        payload = self.store.get_ai_card(pid)
        self.assertEqual(payload["generated_round_seq"], 1)
        self.assertEqual(payload["source_digest"], project["rounds"][-1]["digest"])
        self.assertEqual(fake.tasks().count("card"), card_calls + 1)
        # Every two versions: the first changed version is not due yet.
        self.store.save_preferences({"auto_card_on_create": False, "card_update_interval": 2})
        changed2 = article(self.body.replace("This is the first paragraph", "This is the second changed paragraph"))
        self.store.add_revision(pid, {"main.tex": changed2.encode("utf-8")})
        self.assertEqual(ai.card_after_new_version(self.store, pid)["reason"], "not_due")
        changed3 = article(self.body.replace("This is the first paragraph", "This is the third changed paragraph"))
        self.store.add_revision(pid, {"main.tex": changed3.encode("utf-8")})
        self.assertEqual(ai.card_after_new_version(self.store, pid)["status"], "generated")
        self.assertEqual(self.store.get_ai_card(pid)["generated_round_seq"], 3)
        # An identical copy is not a content change: choosing every version
        # still avoids paying to rebuild the same card.
        self.store.save_preferences({"auto_card_on_create": False, "card_update_interval": 1})
        before_cards = fake.tasks().count("card")
        self.store.clone_latest_revision(pid)
        self.assertEqual(ai.card_after_new_version(self.store, pid)["reason"], "unchanged")
        self.assertEqual(fake.tasks().count("card"), before_cards)
        # Auto-create is optional and skipped when no API is configured.
        self.store.save_ai_settings(
            {"base_url": fake.base_url, "api_key": "", "model": "mock-flash", "reasoning_effort": "medium", "clear_api_key": True}
        )
        self.assertEqual(ai.card_after_new_version(self.store, pid)["reason"], "ai_not_configured")

    def test_schedule_auto_card_refresh_runs_in_background(self):
        fake = FakeOpenAI()
        self.addCleanup(fake.close)
        self.store.save_ai_settings(
            {"base_url": fake.base_url, "api_key": "sk-async-card-123456", "model": "mock-flash", "reasoning_effort": "medium"}
        )
        self.store.save_preferences({"auto_card_on_create": False, "card_update_interval": 1})
        project = self.store.create_project("Async Card", {"main.tex": article(self.body).encode("utf-8")})
        pid = project["id"]
        ai.refresh_paper_card(self.store, pid)
        changed = article(self.body.replace("This is the first paragraph", "This is an asynchronously changed first paragraph"))
        self.store.add_revision(pid, {"main.tex": changed.encode("utf-8")})
        result = ai.schedule_card_after_new_version(self.store, pid)
        self.assertEqual(result["status"], "scheduled")
        deadline = time.time() + 3
        while time.time() < deadline:
            payload = self.store.get_ai_card(pid)
            if payload and payload.get("generated_round_seq") == 1:
                break
            time.sleep(0.02)
        self.assertEqual(self.store.get_ai_card(pid)["generated_round_seq"], 1)

    def test_token_spans_sentence_boundaries_and_strict_custom_scope(self):
        text, units = self._units()
        first = next(u for u in units if u["text"].startswith("This is the first paragraph"))
        for token in first["tokens"]:
            if token["k"] in ("w", "m", "cite"):
                self.assertIn(token["v"], text[token["s"] : token["e"]])
                self.assertGreaterEqual(token["s"], first["start"])
                self.assertLessEqual(token["e"], first["end"])
        _, word = self._token(units, "This is the first paragraph", "paragraph")
        sentence = ai._sentence_scope(first, word["s"], word["e"], text)
        self.assertEqual(sentence["text"], "This is the first paragraph with a cited claim \\cite{a}.")
        _, word2 = self._token(units, "This is the first paragraph", "explains")
        self.assertEqual(ai._sentence_scope(first, word2["s"], word2["e"], text)["text"], "It explains things.")
        _, word3 = self._token(units, "This is the first paragraph", "sentence")
        self.assertEqual(ai._sentence_scope(first, word3["s"], word3["e"], text)["text"], "This is the second sentence.")
        word4 = next(t for t in first["tokens"] if t.get("k") == "w" and t["v"] == "formula")
        self.assertEqual(ai._sentence_scope(first, word4["s"], word4["e"], text)["text"], "The next part introduces a formula:")
        # Word replacement is only for plain words, never for an atomic citation.
        cite = next(t for t in first["tokens"] if t["k"] == "cite")
        with self.assertRaises(StoreError) as ctx:
            ai._word_scope(first, cite["s"], cite["e"], text)
        self.assertEqual(ctx.exception.code, "ai_unsupported_selection")
        # Selecting two adjacent paragraphs in the same section is allowed.
        second, second_word = self._token(units, "Second paragraph follows here", "Second")
        third, third_word = self._token(units, "Third paragraph is adjacent", "section")
        scope, chosen = ai._custom_scope(units, second["start"], third["end"], text)
        self.assertEqual(len(chosen), 2)
        self.assertEqual(scope["kind"], "custom:paragraphs")
        self.assertTrue(scope["text"].startswith("Second paragraph follows here."))
        self.assertTrue(scope["text"].endswith("It closes the section."))
        # A selection spanning an equation must not swallow the equation.
        with self.assertRaises(StoreError) as ctx:
            ai._custom_scope(units, word["s"], second_word["e"], text)
        self.assertEqual(ctx.exception.code, "ai_unsupported_selection")
        # A custom selection strictly inside one paragraph is snapped to token boundaries.
        scope, chosen = ai._custom_scope(units, word["s"], word2["e"], text)
        self.assertEqual(len(chosen), 1)
        self.assertEqual(scope["text"], "paragraph with a cited claim \\cite{a}. It explains")
        self.assertLess(len(scope["text"]), len(first["text"]))

    def test_suggest_refine_apply_and_paper_card_cache(self):
        fake = FakeOpenAI()
        self.addCleanup(fake.close)
        self.store.save_ai_settings(
            {"base_url": fake.base_url, "api_key": "sk-test-key-123456", "model": "mock-flash", "reasoning_effort": "medium"}
        )
        text, units = self._units()
        first = next(u for u in units if u["text"].startswith("This is the first paragraph"))
        _, word = self._token(units, "This is the first paragraph", "paragraph")
        digest = self.project["rounds"][-1]["digest"]

        word_result = ai.suggest(
            self.store,
            self.pid,
            {"round_id": self.rid, "base_digest": digest, "action": "word", "anchor": {"start": word["s"], "end": word["e"]}},
        )
        self.assertEqual(word_result["scope"]["text"], "paragraph")
        self.assertEqual(len(word_result["result"]["candidates"]), 6)
        self.assertTrue(word_result["card_generated"])
        self.assertEqual(fake.tasks()[-2:], ["card", "word"])
        self.assertEqual(fake.calls[-1]["model"], "mock-flash")
        self.assertEqual(fake.calls[-1]["reasoning_effort"], "medium")
        word_system = "\n".join(m["content"] for m in fake.calls[-1]["messages"] if m["role"] == "system")
        word_prompt = "\n".join(m["content"] for m in fake.calls[-1]["messages"] if m["role"] == "user")
        self.assertIn("[PAPER CARD", word_system)
        self.assertIn("Structured templates for small reading groups.", word_system)
        self.assertIn("[TARGET WORD]", word_prompt)
        self.assertNotIn("Third paragraph", word_prompt)  # only local neighbours, not the whole paper
        self.assertLess(len(word_prompt), 6000)
        # The first request pays for the one-time paper-card call as well.
        self.assertEqual(word_result["usage"]["request"]["calls"], 2)
        self.assertEqual(word_result["usage"]["request"]["card_calls"], 1)
        self.assertEqual(word_result["usage"]["request"]["total_tokens"], 240)
        self.assertIsNone(word_result["usage"]["request"]["cache_hit_tokens"])
        self.assertIsNone(word_result["usage"]["request"]["cost_cny"])  # mock endpoint is not official
        self.assertEqual(word_result["usage"]["round"]["total_tokens"], 240)
        self.assertEqual(word_result["usage"]["project"]["total_tokens"], 240)
        self.assertEqual(word_result["session_turns"], 1)

        # Reopening without an explicit regenerate restores the saved result
        # and does not call the model again.
        calls_before = len(fake.calls)
        restored_word = ai.suggest(
            self.store,
            self.pid,
            {"round_id": self.rid, "base_digest": digest, "action": "word", "anchor": {"start": word["s"], "end": word["e"]}, "reuse": True},
        )
        self.assertTrue(restored_word["restored"])
        self.assertFalse(restored_word["regenerated"])
        self.assertEqual(len(fake.calls), calls_before)
        self.assertEqual(restored_word["result"]["candidates"], word_result["result"]["candidates"])
        self.assertEqual(restored_word["usage"]["request"]["calls"], 0)
        # Ledgers written before candidate_pool/last_result existed can still
        # be restored from their assistant history.
        legacy_key = word_result["session_key"]
        legacy = self.store.get_ai_session(self.pid, legacy_key)
        legacy.pop("candidate_pool", None)
        legacy.pop("last_result", None)
        self.store.save_ai_session(self.pid, legacy_key, legacy)
        legacy_restored = ai.suggest(
            self.store,
            self.pid,
            {"round_id": self.rid, "base_digest": digest, "action": "word", "anchor": {"start": word["s"], "end": word["e"]}, "reuse": True},
        )
        self.assertTrue(legacy_restored["restored"])
        self.assertEqual(legacy_restored["result"]["candidates"], word_result["result"]["candidates"])
        self.assertEqual(len(fake.calls), calls_before)

        # Re-opening the same word/function in the same round reuses its
        # conversation instead of starting from zero.
        word_again = ai.suggest(
            self.store,
            self.pid,
            {"round_id": self.rid, "base_digest": digest, "action": "word", "anchor": {"start": word["s"], "end": word["e"]}},
        )
        self.assertTrue(word_again["regenerated"])
        self.assertEqual(word_again["session_key"], word_result["session_key"])
        self.assertEqual(word_again["session_turns"], 2)
        self.assertFalse(word_again["card_generated"])
        word_again_user = "\n".join(m["content"] for m in fake.calls[-1]["messages"] if m["role"] == "user")
        self.assertIn("[REGENERATE — same word", word_again_user)
        self.assertTrue(any(m["role"] == "assistant" for m in fake.calls[-1]["messages"]))
        self.assertEqual(word_again["usage"]["request"]["calls"], 1)
        self.assertEqual(word_again["usage"]["request"]["card_calls"], 0)
        self.assertEqual(word_again["usage"]["round"]["calls"], 3)
        self.assertEqual(word_again["usage"]["round"]["total_tokens"], 360)
        # Regenerating appends fresh candidates and keeps every old candidate.
        self.assertEqual(len(word_again["result"]["candidates"]), 12)
        self.assertEqual(word_again["result"]["candidates"][0]["word"], "Fresh")
        self.assertEqual(word_again["new_candidate_count"], 6)
        self.assertEqual(
            [c["word"] for c in word_again["result"]["candidates"][6:]],
            [c["word"] for c in word_result["result"]["candidates"]],
        )
        calls_before = len(fake.calls)
        restored_pool = ai.suggest(
            self.store,
            self.pid,
            {"round_id": self.rid, "base_digest": digest, "action": "word", "anchor": {"start": word["s"], "end": word["e"]}, "reuse": True},
        )
        self.assertEqual(restored_pool["result"]["candidates"], word_again["result"]["candidates"])
        self.assertEqual(len(fake.calls), calls_before)
        # A sentence at the same clicked token is a different granularity and
        # therefore a separate session.

        sentence_result = ai.suggest(
            self.store,
            self.pid,
            {"round_id": self.rid, "base_digest": digest, "action": "sentence", "anchor": {"start": word["s"], "end": word["e"]}},
        )
        self.assertEqual(sentence_result["scope"]["text"], "This is the first paragraph with a cited claim \\cite{a}.")
        self.assertEqual(sentence_result["result"]["replacement"], "Polished sentence.")
        self.assertTrue(any("引用" in warning for warning in sentence_result["warnings"]))
        self.assertFalse(sentence_result["card_generated"])
        self.assertEqual(fake.tasks()[-1], "sentence")
        self.assertNotEqual(sentence_result["session_key"], word_result["session_key"])
        self.assertEqual(sentence_result["session_turns"], 1)
        calls_before = len(fake.calls)
        restored_sentence = ai.suggest(
            self.store,
            self.pid,
            {"round_id": self.rid, "base_digest": digest, "action": "sentence", "anchor": {"start": word["s"], "end": word["e"]}, "reuse": True},
        )
        self.assertTrue(restored_sentence["restored"])
        self.assertEqual(restored_sentence["result"]["replacement"], "Polished sentence.")
        self.assertEqual(len(fake.calls), calls_before)
        # A follow-up prompt is stateless: it carries only the current suggestion and instruction.
        refined = ai.suggest(
            self.store,
            self.pid,
            {
                "round_id": self.rid,
                "base_digest": digest,
                "action": "sentence",
                "scope": {"start": sentence_result["scope"]["start"], "end": sentence_result["scope"]["end"]},
                "current": sentence_result["result"]["replacement"],
                "prompt": "再短一点",
            },
        )
        self.assertTrue(refined["refine"])
        self.assertEqual(refined["result"]["replacement"], "Shorter polished sentence.")
        self.assertTrue(refined["refine"])
        self.assertEqual(refined["session_turns"], 2)
        self.assertEqual(refined["session_key"], sentence_result["session_key"])
        refine_prompt = "\n".join(m["content"] for m in fake.calls[-1]["messages"] if m["role"] == "user")
        self.assertIn("[CURRENT SUGGESTION", refine_prompt)
        self.assertIn("再短一点", refine_prompt)
        self.assertIn("Polished sentence.", refine_prompt)
        self.assertTrue(any(m["role"] == "assistant" for m in fake.calls[-1]["messages"]))
        calls_before = len(fake.calls)
        restored_refined = ai.suggest(
            self.store,
            self.pid,
            {"round_id": self.rid, "base_digest": digest, "action": "sentence", "anchor": {"start": word["s"], "end": word["e"]}, "reuse": True},
        )
        self.assertTrue(restored_refined["restored"])
        self.assertEqual(restored_refined["result"]["replacement"], "Shorter polished sentence.")
        self.assertEqual(len(fake.calls), calls_before)
        _, explain_word = self._token(units, "This is the first paragraph", "explains")
        paragraph = ai.suggest(
            self.store,
            self.pid,
            {"round_id": self.rid, "base_digest": digest, "action": "paragraph", "anchor": {"start": explain_word["s"], "end": explain_word["e"]}},
        )
        self.assertTrue(paragraph["scope"]["text"].startswith("This is the first paragraph"))
        self.assertTrue(paragraph["scope"]["text"].endswith("The next part introduces a formula:"))
        self.assertFalse(paragraph["card_generated"])

        second, second_word = self._token(units, "Second paragraph follows here", "Second")
        third, third_word = self._token(units, "Third paragraph is adjacent", "section")
        custom = ai.suggest(
            self.store,
            self.pid,
            {
                "round_id": self.rid,
                "base_digest": digest,
                "action": "custom",
                "anchor": {"start": second_word["s"], "end": third_word["e"]},
                "prompt": "Combine these two paragraphs.",
            },
        )
        self.assertEqual(custom["scope"]["kind"], "custom:paragraphs")
        self.assertEqual(custom["result"]["replacement"], "Combined custom text.")
        calls_before = len(fake.calls)
        restored_custom = ai.suggest(
            self.store,
            self.pid,
            {
                "round_id": self.rid,
                "base_digest": digest,
                "action": "custom",
                "anchor": {"start": second_word["s"], "end": third_word["e"]},
                "reuse": True,
            },
        )
        self.assertTrue(restored_custom["restored"])
        self.assertEqual(restored_custom["result"]["replacement"], "Combined custom text.")
        self.assertEqual(len(fake.calls), calls_before)
        miss_custom = ai.suggest(
            self.store,
            self.pid,
            {"round_id": self.rid, "base_digest": digest, "action": "custom", "anchor": {"start": second_word["s"], "end": second_word["e"]}, "reuse": True},
        )
        self.assertTrue(miss_custom["restore_miss"])
        self.assertEqual(len(fake.calls), calls_before)
        before = text
        expected = custom["scope"]["text"]
        applied = ai.apply_suggestion(
            self.store,
            self.pid,
            {
                "round_id": self.rid,
                "base_digest": digest,
                "start": custom["scope"]["start"],
                "end": custom["scope"]["end"],
                "expected_text": expected,
                "replacement": custom["result"]["replacement"],
            },
        )
        self.assertTrue(applied["created_copy"])
        self.assertEqual(len(applied["project"]["rounds"]), 2)
        self.assertTrue(applied["round"]["editable"])
        self.assertFalse(applied["project"]["rounds"][0]["editable"])
        new_text = self.store.get_main_source(self.pid, applied["round"]["id"])["text"]
        self.assertEqual(new_text, before[: custom["scope"]["start"]] + "Combined custom text." + before[custom["scope"]["end"] :])
        # The old uploaded snapshot is untouched and stale ranges are rejected.
        self.assertEqual(self.store.get_main_source(self.pid, self.rid)["text"], before)
        with self.assertRaises(StoreError) as stale:
            ai.apply_suggestion(
                self.store,
                self.pid,
                {
                    "round_id": self.rid,
                    "base_digest": digest,
                    "start": custom["scope"]["start"],
                    "end": custom["scope"]["end"],
                    "expected_text": expected,
                    "replacement": "late",
                },
            )
        self.assertEqual(stale.exception.code, "round_not_latest")
        # Paragraph text changed, but the paper-level card stays valid because
        # its fingerprint is based on title/abstract/headings/contributions.
        card_calls = fake.tasks().count("card")
        new_text_now, new_units = self._units(applied["round"]["id"])
        any_word = next(t for u in new_units if u["kind"] == "paragraph" for t in u["tokens"] if t["k"] == "w")
        ai.suggest(
            self.store,
            self.pid,
            {
                "round_id": applied["round"]["id"],
                "base_digest": applied["round"]["digest"],
                "action": "word",
                "anchor": {"start": any_word["s"], "end": any_word["e"]},
            },
        )
        self.assertEqual(fake.tasks().count("card"), card_calls)

    def test_http_settings_test_and_suggest_apply_routes(self):
        fake = FakeOpenAI()
        self.addCleanup(fake.close)
        http_store = Store(self.tmp / "http-data", None)
        server = make_server("127.0.0.1", 0, http_store)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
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
            self.assertFalse(call("GET", "/api/ai/settings")["configured"])
            with self.assertRaises(HTTPError) as bad:
                call("PUT", "/api/ai/settings", {"base_url": "ftp://x", "model": "m", "api_key": "k"})
            self.assertEqual(bad.exception.code, 400)
            bad.exception.close()
            saved = call(
                "PUT",
                "/api/ai/settings",
                {"base_url": fake.base_url, "model": "mock-flash", "api_key": "sk-route-key-123456", "reasoning_effort": "medium"},
            )
            self.assertTrue(saved["configured"])
            self.assertNotIn("api_key", saved)
            self.assertTrue(call("POST", "/api/ai/settings/test", {})["ok"])
            project = call(
                "POST",
                "/api/projects",
                {"title": "HTTP AI", "files": [{"path": "main.tex", "data": __import__("base64").b64encode(article(self.body).encode()).decode()}]},
            )["project"]
            pid, rid = project["id"], project["rounds"][-1]["id"]
            text, _, round_ = http_store.get_main_source_normalized(pid, rid)
            doc = http_store.get_analysis(pid, round_)
            units = ai._editable_units(doc, text)
            _, word = self._token(units, "This is the first paragraph", "paragraph")
            suggested = call(
                "POST",
                f"/api/projects/{pid}/ai/suggest",
                {
                    "round_id": rid,
                    "base_digest": project["rounds"][-1]["digest"],
                    "action": "sentence",
                    "anchor": {"start": word["s"], "end": word["e"]},
                },
            )
            self.assertEqual(suggested["scope"]["text"], "This is the first paragraph with a cited claim \\cite{a}.")
            applied = call(
                "POST",
                f"/api/projects/{pid}/ai/apply",
                {
                    "round_id": rid,
                    "base_digest": suggested["base_digest"],
                    "start": suggested["scope"]["start"],
                    "end": suggested["scope"]["end"],
                    "expected_text": suggested["scope"]["text"],
                    "replacement": "Polished sentence.",
                },
            )
            self.assertTrue(applied["created_copy"])
            card = call("GET", f"/api/projects/{pid}/ai/card")
            self.assertTrue(card["card"])
            self.assertEqual(card["card"]["field"], "Efficient neural sequence modeling")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)


if __name__ == "__main__":
    unittest.main()
