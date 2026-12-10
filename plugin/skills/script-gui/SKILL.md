---
name: script-gui
description: >-
  Control and inspect Windows desktop applications through the script-gui
  MCP server. Use when the user asks to inspect, click, type into, focus, snap, or
  automate native Windows desktop applications outside the built-in browser.
---

# Script GUI Workflow (`script-gui` v0.3.0)

Operate in **`visual` mode by default** while minimizing LLM round-trips so execution
feels responsive and clearly visible step by step.

## 1. Minimize Round-Trips (1-Batch Launches, Snapping & Focus)
1. Call `list_windows` (with `include_minimized=True`, or `include_untitled=True` for borderless widgets) to see open windows and monitor DPI layout.
2. If the target app is already open, call `manage_window(action="focus", hwnd=...)` or use `focus_window` inside `desktop_act`. Use `manage_window(action="snap", snap_position="left"|"right"|"center"|...)` to arrange windows cleanly on the monitor work area.
3. To launch an app visibly through Start/Search in **one single `desktop_act` call**, batch:
   `open_start` -> `sleep(0.5)` -> `type_text("app name")` -> `sleep(0.5)` -> `key_press("enter")` -> `wait_for(title_contains=...)`.

## 2. Fast UI Observation (`observe_ui`)
- Keep `compact=True` (default) so elements, `[ref]` IDs, patterns, and live states (`(checked)`, `(selected)`, `(expanded)`) stay inline as 1-line summaries.
- Keep `include_screenshot=None` (auto) by default: it skips screenshots automatically when UIA controls exist and attaches a Set-of-Mark screenshot automatically when UIA finds 0 controls (e.g. games/canvas/Electron apps).
- **Important Coordinate Rule**: All tool coordinates (`list_windows`, `observe_ui`, `ocr_screen`, `desktop_act`) use **physical screen pixels**. If a screenshot was resized down (`max_image_width`), check `screenshot.image_scale` before mapping visual image coordinates to screen clicks.
- For canvas/Electron/game windows with 0 UIA elements, use `ocr_screen(hwnd=..., language="en-US" | "ar-SA", search_text=...)` OR act directly in `desktop_act` via `click_text` / `wait_for(ocr_text=...)`.

## 3. Execute Step-by-Step Actions (`desktop_act`)
- Keep `pace="visual"` (the default: smooth `220ms` cursor glide, `70ms` hover, `18ms` char typing, `220ms` step delay). Use `pace="fast"` only when requested.
- Prefer `[ref]` IDs (`click(ref=12)`, `uia_invoke(ref=5)`, `uia_toggle(ref=8, state="on")`, `uia_scroll(ref=15)`, `type_text(ref=3, text="...")`) and `click_text(text="...", title_contains="...")` for canvas/OCR targets.
- Pass `secret=True` on `type_text` when entering passwords or tokens so audit logs mask the text.
- Use `wait_for` (`title_contains`, `element_name`, or `ocr_text`) instead of fixed `sleep` whenever waiting for UI readiness.

## 4. Verify & Respect Safety Guardrails
- Re-run `observe_ui(include_screenshot=False)` after a batch when UIA state checks suffice.
- Keep Antigravity self-protection enabled (`allow_protected_windows=False`) unless explicitly instructed otherwise.
- Review or filter recent calls anytime with `get_action_log(action_filter=..., status_filter=...)`.
