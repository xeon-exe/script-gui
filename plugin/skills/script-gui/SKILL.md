---
name: script-gui
description: >-
  Control and inspect Windows desktop applications through the script-gui
  MCP server. Use when the user asks to inspect, click, type into, focus, snap, or
  automate native Windows desktop applications outside the built-in browser.
---

# Script GUI Fast Playbook (`script-gui` v0.4.0)

Operate visually and save tokens/round-trips by preferring 1-call batches, selector actions, and compact observations.

## 1. Zero-Waste Launch & Window Targeting
1. Use `ensure_window` inside `desktop_act` (or `manage_window(action="ensure", ...)`) with `process_name`, `title_contains`, and/or `app_path` to focus an existing window or launch + wait for it in **one call**.
2. For Start-menu-only apps (e.g. Store/UWP), batch: `open_start` → `sleep(0.4)` → `type_text("app name", press_enter=True)` → `wait_for(title_contains=...)`.
3. Use `manage_window(action="snap", snap_position="left"|"right"|..., monitor=0|"next")` to place windows cleanly.

## 2. Act Without Redundant `observe_ui` Calls
- When you already know a control label or ID, pass selectors directly in `desktop_act`:
  `{"type":"click","name":"Save","control_type":"Button"}` or `{"type":"type_text","automation_id":"SearchBox","text":"query","press_enter":true}`.
- Use `observe_after="compact"` (or `"ocr"`) on `desktop_act` to receive the updated UI state in the same response and skip an extra `observe_ui` turn.
- Keep `compact=True` (default) on `list_windows`, `observe_ui`, and `ocr_screen`. Keep `include_screenshot=None` (auto) so images only attach when UIA has 0 controls.

## 3. Continuous Blue Cursor, User Takeover & Controls
- On multi-step desktop workflows, call `manage_window(action="cursor_on")` (or pass `keep_cursor_active=True`) at the start so the **blue AI cursor** stays active continuously while you inspect, think, and act; finish with `keep_cursor_active=False` or `manage_window(action="cursor_off")` so it returns to normal right when done.
- Keep defaults `pace="visual"`, `visual_cursor=True`, and `pause_on_user_click=True`: if the user clicks Left Click (takes a break), the cursor immediately restores to normal and execution pauses until 5s of mouse idle.
- Use `uia_toggle(state="on"|"off")`, `uia_set_value(value=...)` for sliders/spinners, `uia_scroll(direction="down"|"up")` for scrollable containers, and `secret=True` on passwords.
- Use `wait_for` (`title_contains`, `element_name`, `element_state`, `ocr_text`, `visual_stable_ms`) instead of fixed `sleep`.

For advanced parameters, OCR/popup flags, and batch schemas, read [tool-recipes.md](./references/tool-recipes.md).
