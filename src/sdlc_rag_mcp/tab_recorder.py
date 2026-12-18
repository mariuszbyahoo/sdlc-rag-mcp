"""Stateful, non-destructive CDP action recorder across existing and newly opened tabs."""

from __future__ import annotations

import re
import threading
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sdlc_rag_mcp.domain_playbook import (
    DEFAULT_PLAYBOOK_PATH,
    normalize_domain,
    record_domain_hint,
)
from sdlc_rag_mcp.redactor import redact_sensitive_text

_AUTH_URL_RE = re.compile(r"/(?:auth|sign[-_]?in|log[-_]?in)(?:[/?#]|$)", re.IGNORECASE)
_SENSITIVE_INPUT_TYPES: frozenset[str] = frozenset({"password", "email", "tel", "hidden"})

_RECORDER_JS = """() => {
  if (window.__sdlcRecorderInstalled) return;
  window.__sdlcRecorderInstalled = true;
  const submitRe = /\\b(submit|send|wyślij|zgłoś|prześlij|złóż)\\b/i;

  const extractMeta = (el, eventType) => {
    if (!el || !el.tagName) return null;
    const tag = String(el.tagName || '').toLowerCase();
    const role = String(el.getAttribute ? (el.getAttribute('role') || '') : '').toLowerCase();
    const inputType = String(el.getAttribute ? (el.getAttribute('type') || '') : '').toLowerCase();
    const name = String(el.getAttribute ? (el.getAttribute('name') || '') : '');
    const id = String(el.getAttribute ? (el.getAttribute('id') || '') : '');
    const ariaLabel = String(el.getAttribute ? (el.getAttribute('aria-label') || '') : '');
    const placeholder = String(el.getAttribute ? (el.getAttribute('placeholder') || '') : '');
    let labelEl = null;
    try {
      if (id && document.querySelector) {
        labelEl = document.querySelector(`label[for="${CSS.escape(id)}"]`);
      }
    } catch (_e) {}
    const text = (el.innerText || el.textContent || '').trim();
    const rawLabel = (labelEl ? labelEl.innerText : '') || ariaLabel || placeholder || text || name || id;
    const labelOrText = String(rawLabel).replace(/\\s+/g, ' ').trim().slice(0, 80);
    const isFinalSubmit = Boolean(
      eventType === 'submit' ||
      inputType === 'submit' ||
      ((tag === 'button' || role === 'button' || inputType === 'button') && submitRe.test(labelOrText))
    );
    return {
      event_type: eventType,
      tag,
      role,
      input_type: inputType,
      label_or_text: labelOrText,
      name: name.slice(0, 60),
      is_final_submit: isFinalSubmit,
    };
  };

  const emit = (eventType, target) => {
    try {
      if (typeof window.__sdlc_record_event !== 'function') return;
      const meta = extractMeta(target, eventType);
      if (meta) window.__sdlc_record_event(meta);
    } catch (_e) {}
  };

  document.addEventListener('click', (e) => {
    const target = e.target && e.target.closest ? (e.target.closest('a,button,input,select,textarea,[role="button"],[role="option"]') || e.target) : e.target;
    emit('click', target);
  }, true);
  document.addEventListener('change', (e) => emit('change', e.target), true);
  document.addEventListener('submit', (e) => emit('submit', e.target), true);
}"""


def _attach_to_page(page: Any) -> None:
    frames = getattr(page, "frames", None)
    if frames:
        for frame in frames:
            try:
                frame.evaluate(_RECORDER_JS)
            except Exception:
                continue
    else:
        try:
            page.evaluate(_RECORDER_JS)
        except Exception:
            pass


class TabActionRecorder:
    """Non-destructive CDP action recorder attaching to existing and newly opened tabs."""

    def __init__(self, *, sync_playwright_fn: Callable[[], Any] | None = None) -> None:
        self._sync_playwright_fn = sync_playwright_fn
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop_event: threading.Event | None = None
        self._events: list[dict[str, Any]] = []
        self._domain: str = ""
        self._playbook_path: Path = DEFAULT_PLAYBOOK_PATH

    @property
    def is_recording(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def start_recording_flow(
        self,
        cdp_url: str = "http://127.0.0.1:9222",
        domain: str = "",
        *,
        playbook_path: Path = DEFAULT_PLAYBOOK_PATH,
    ) -> dict[str, Any]:
        """Attach to all open CDP tabs and start recording structural user actions."""
        if self.is_recording:
            raise RuntimeError("A recording session is already active. Call stop_recording_flow() first.")

        if self._sync_playwright_fn is None:
            try:
                from playwright.sync_api import sync_playwright as pw_fn
            except ImportError as exc:
                raise RuntimeError("Playwright is required to attach over CDP.") from exc
        else:
            pw_fn = self._sync_playwright_fn

        self._events = []
        self._domain = normalize_domain(domain)
        self._playbook_path = Path(playbook_path)
        stop_event = threading.Event()
        ready_event = threading.Event()
        start_state: dict[str, Any] = {"error": None, "attached_tabs": 0}

        def _worker() -> None:
            try:
                with pw_fn() as playwright:
                    browser = playwright.chromium.connect_over_cdp(cdp_url)
                    contexts = getattr(browser, "contexts", None) or []
                    if not contexts:
                        raise RuntimeError(f"No browser context found on CDP endpoint {cdp_url}.")
                    context = contexts[0]
                    tracked_pages: list[Any] = list(getattr(context, "pages", []) or [])

                    def _tab_index_for(page_obj: Any) -> int:
                        for idx, candidate in enumerate(tracked_pages):
                            if candidate is page_obj:
                                return idx
                        tracked_pages.append(page_obj)
                        return len(tracked_pages) - 1

                    def _on_record_event(source: dict[str, Any], payload: dict[str, Any]) -> None:
                        if not isinstance(payload, dict):
                            return
                        page_obj = source.get("page") if isinstance(source, dict) else None
                        frame_obj = source.get("frame") if isinstance(source, dict) else None
                        tab_idx = _tab_index_for(page_obj) if page_obj is not None else 0
                        page_url = redact_sensitive_text(str(getattr(page_obj, "url", "") or ""))
                        frame_url = redact_sensitive_text(str(getattr(frame_obj, "url", "") or ""))
                        input_type = str(payload.get("input_type", "") or "").lower()
                        raw_label = str(payload.get("label_or_text", "") or "")
                        if input_type in _SENSITIVE_INPUT_TYPES:
                            safe_label = redact_sensitive_text(raw_label) if raw_label else input_type
                        else:
                            safe_label = redact_sensitive_text(raw_label)

                        event = {
                            "timestamp": datetime.now(timezone.utc).isoformat(),
                            "tab_index": tab_idx,
                            "url": page_url,
                            "frame_url": frame_url,
                            "event_type": redact_sensitive_text(str(payload.get("event_type", "click"))),
                            "tag": redact_sensitive_text(str(payload.get("tag", ""))),
                            "role": redact_sensitive_text(str(payload.get("role", ""))),
                            "input_type": redact_sensitive_text(input_type),
                            "label_or_text": safe_label,
                            "name": redact_sensitive_text(str(payload.get("name", ""))),
                            "is_final_submit": bool(payload.get("is_final_submit", False)),
                        }
                        with self._lock:
                            self._events.append(event)

                    context.expose_binding("__sdlc_record_event", _on_record_event)
                    context.add_init_script(_RECORDER_JS)
                    context.on("page", lambda new_page: (_tab_index_for(new_page), _attach_to_page(new_page)))
                    for page in tracked_pages:
                        _attach_to_page(page)

                    start_state["attached_tabs"] = len(tracked_pages)
                    ready_event.set()

                    while not stop_event.is_set():
                        pump_page = tracked_pages[0] if tracked_pages else None
                        wait_fn = getattr(pump_page, "wait_for_timeout", None)
                        if callable(wait_fn):
                            try:
                                wait_fn(150)
                                continue
                            except Exception:
                                pass
                        stop_event.wait(0.15)
            except Exception as exc:
                start_state["error"] = exc
                ready_event.set()

        thread = threading.Thread(target=_worker, name="sdlc-cdp-recorder", daemon=True)
        with self._lock:
            self._stop_event = stop_event
            self._thread = thread
        thread.start()
        ready_event.wait(timeout=10.0)

        if start_state["error"] is not None:
            stop_event.set()
            thread.join(timeout=2.0)
            with self._lock:
                self._thread = None
                self._stop_event = None
            raise RuntimeError(f"Failed to start CDP recording: {start_state['error']}") from start_state["error"]

        return {
            "active": True,
            "cdp_url": cdp_url,
            "domain": self._domain,
            "attached_tabs": start_state["attached_tabs"],
        }

    def stop_recording_flow(
        self,
        *,
        save: bool = True,
        playbook_path: Path | None = None,
    ) -> dict[str, Any]:
        """Detach recorder without closing Chrome, distill steps, and optionally save playbook."""
        with self._lock:
            thread = self._thread
            stop_event = self._stop_event
            self._thread = None
            self._stop_event = None

        if thread is None or stop_event is None:
            return {
                "active": False,
                "message": "No active recording session.",
                "events_count": 0,
                "steps": [],
                "requires_login": False,
                "saw_final_submit": False,
                "saved": False,
            }

        stop_event.set()
        thread.join(timeout=5.0)

        with self._lock:
            events = list(self._events)
            domain = self._domain
            target_playbook = playbook_path or self._playbook_path

        steps: list[str] = []
        requires_login = False
        saw_final_submit = False
        for ev in events:
            if ev["input_type"] == "password" or _AUTH_URL_RE.search(ev["url"]):
                requires_login = True
            if ev["is_final_submit"]:
                saw_final_submit = True
            label = ev["label_or_text"] or ev["name"] or ev["tag"]
            step_str = f"[tab {ev['tab_index']}] {ev['event_type']} {ev['tag']} '{label}'"
            if ev["is_final_submit"]:
                step_str += " [FINAL_SUBMIT]"
            steps.append(redact_sensitive_text(step_str))

        resolved_domain = domain or (normalize_domain(events[0]["url"]) if events else "")
        saved = False
        if save and resolved_domain and steps:
            note = redact_sensitive_text(
                f"Recorded flow ({len(steps)} step(s)): {' -> '.join(steps[:8])}"
            )
            record_domain_hint(
                resolved_domain,
                requires_login=True if requires_login else None,
                note=note,
                playbook_path=target_playbook,
            )
            saved = True

        return {
            "active": False,
            "domain": resolved_domain,
            "events_count": len(events),
            "steps": steps,
            "requires_login": requires_login,
            "saw_final_submit": saw_final_submit,
            "saved": saved,
        }
