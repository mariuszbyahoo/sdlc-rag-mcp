"""Offline unit tests for stateful, non-destructive CDP TabActionRecorder."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from sdlc_rag_mcp.tab_recorder import TabActionRecorder


class _FakeFrame:
    def __init__(self, url: str) -> None:
        self.url = url
        self.eval_calls: list[str] = []

    def evaluate(self, js: str) -> None:
        self.eval_calls.append(js)


class _FakePage:
    def __init__(self, url: str, frames: list[_FakeFrame] | None = None) -> None:
        self.url = url
        self.frames = frames or [_FakeFrame(url)]
        self.eval_calls: list[str] = []
        self.closed = False
        self.reloaded = False

    def evaluate(self, js: str) -> None:
        self.eval_calls.append(js)

    def wait_for_timeout(self, _ms: int) -> None:
        pass

    def close(self) -> None:
        self.closed = True

    def reload(self) -> None:
        self.reloaded = True


class _FakeContext:
    def __init__(self, pages: list[_FakePage]) -> None:
        self.pages = pages
        self.init_scripts: list[str] = []
        self.bindings: dict[str, object] = {}
        self.handlers: dict[str, list[object]] = {}
        self.closed = False

    def add_init_script(self, script: str) -> None:
        self.init_scripts.append(script)

    def expose_binding(self, name: str, fn: object) -> None:
        self.bindings[name] = fn

    def on(self, event: str, fn: object) -> None:
        self.handlers.setdefault(event, []).append(fn)

    def emit_page(self, page: _FakePage) -> None:
        self.pages.append(page)
        for fn in self.handlers.get("page", []):
            fn(page)  # type: ignore[operator]

    def close(self) -> None:
        self.closed = True


class TestTabActionRecorder(unittest.TestCase):
    def test_recorder_contract_preexisting_tabs_new_tab_empty_and_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            playbook_path = root / ".cache" / "domain_playbooks.json"

            with self.subTest(case="stop_with_no_active_session"):
                rec = TabActionRecorder()
                res = rec.stop_recording_flow(save=True, playbook_path=playbook_path)
                self.assertFalse(res["active"])
                self.assertEqual(res["events_count"], 0)
                self.assertEqual(res["steps"], [])

            with self.subTest(case="attach_preexisting_capture_new_tab_redact_and_detach_only"):
                existing_page = _FakePage(
                    "https://insitu.wd1.myworkdayjobs.com/en-US/Careers/job/Dev_1",
                    frames=[
                        _FakeFrame("https://insitu.wd1.myworkdayjobs.com/en-US/Careers/job/Dev_1"),
                        _FakeFrame("https://insitu.wd1.myworkdayjobs.com/iframe/form"),
                    ],
                )
                ctx = _FakeContext([existing_page])
                browser_closed = {"value": False}
                fake_browser = SimpleNamespace(
                    contexts=[ctx],
                    close=lambda: browser_closed.__setitem__("value", True),
                )

                class _FakePWCM:
                    def __enter__(self):
                        return SimpleNamespace(
                            chromium=SimpleNamespace(connect_over_cdp=lambda _u: fake_browser)
                        )

                    def __exit__(self, *_a):
                        return False

                recorder = TabActionRecorder(sync_playwright_fn=lambda: _FakePWCM())
                started = recorder.start_recording_flow(
                    cdp_url="http://127.0.0.1:9222",
                    domain="insitu.wd1.myworkdayjobs.com",
                    playbook_path=playbook_path,
                )
                self.assertTrue(started["active"])
                self.assertEqual(started["attached_tabs"], 1)
                self.assertIn("__sdlc_record_event", ctx.bindings)
                self.assertTrue(ctx.init_scripts)
                self.assertTrue(existing_page.frames[0].eval_calls)
                self.assertTrue(existing_page.frames[1].eval_calls)
                self.assertFalse(existing_page.reloaded)

                binding_fn = ctx.bindings["__sdlc_record_event"]
                # 1. Click Apply on pre-existing tab
                binding_fn(  # type: ignore[operator]
                    {"page": existing_page, "frame": existing_page.frames[0]},
                    {
                        "event_type": "click",
                        "tag": "a",
                        "role": "button",
                        "input_type": "",
                        "label_or_text": "Apply for AIzaSySecretKey12345678901234567890",
                        "name": "apply_btn",
                        "is_final_submit": False,
                    },
                )
                # 2. Newly spawned tab via context.on("page")
                new_page = _FakePage("https://insitu.wd1.myworkdayjobs.com/en-US/Careers/login")
                ctx.emit_page(new_page)
                self.assertTrue(new_page.frames[0].eval_calls)

                # 3. Password/email/tel/hidden events must NEVER store sensitive values
                binding_fn(  # type: ignore[operator]
                    {"page": new_page, "frame": new_page.frames[0]},
                    {
                        "event_type": "change",
                        "tag": "input",
                        "role": "",
                        "input_type": "password",
                        "label_or_text": "Password",
                        "name": "password",
                        "value": "MySuperSecretPassword!99",
                        "is_final_submit": False,
                    },
                )
                binding_fn(  # type: ignore[operator]
                    {"page": new_page, "frame": new_page.frames[0]},
                    {
                        "event_type": "click",
                        "tag": "button",
                        "role": "button",
                        "input_type": "submit",
                        "label_or_text": "Submit Application",
                        "name": "submit",
                        "is_final_submit": True,
                    },
                )

                stopped = recorder.stop_recording_flow(save=True, playbook_path=playbook_path)
                self.assertFalse(stopped["active"])
                self.assertEqual(stopped["events_count"], 3)
                self.assertTrue(stopped["requires_login"])
                self.assertTrue(stopped["saw_final_submit"])
                self.assertFalse(browser_closed["value"])
                self.assertFalse(ctx.closed)
                self.assertFalse(existing_page.closed)
                self.assertFalse(new_page.closed)

                serialized = json.dumps(stopped)
                self.assertNotIn("MySuperSecretPassword!99", serialized)
                self.assertNotIn("AIzaSySecretKey12345678901234567890", serialized)
                self.assertTrue(playbook_path.is_file())
                pb_text = playbook_path.read_text(encoding="utf-8")
                self.assertIn("insitu.wd1.myworkdayjobs.com", pb_text)
                self.assertNotIn("MySuperSecretPassword!99", pb_text)


if __name__ == "__main__":
    unittest.main()
