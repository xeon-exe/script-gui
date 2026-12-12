---
name: desktop-debug
description: >-
  Diagnose and fix failures when automating unfamiliar or stubborn Windows desktop
  applications with script-gui (missed clicks, focus blocked by Windows/UAC,
  missing UIA elements, DPI scaling offsets, or popup isolation). Use when an action fails,
  misses its target, or before automating a complex new desktop app.
---

# Desktop GUI Diagnostics & App Profiling

Run this 4-step triage whenever clicks miss, focus fails, or UIA/OCR returns unexpected results.

## 1. Check Window State, DPI & Audit Log
1. Run `get_action_log(status_filter="error", limit=10)` to inspect the exact failure reason.
2. Run `list_windows(compact=False, include_minimized=True, include_untitled=True)` and check:
   - **DPI / Multi-monitor**: verify `monitors` scale factors (`1.0`, `1.25`, `1.5`) and confirm all target coordinates are physical pixels matching `window.rect`.
   - **Minimized / Cloaked**: if `is_minimized=True`, call `manage_window(action="focus", hwnd=...)` before observing or clicking.

## 2. Diagnose Focus & UAC / Elevation Blocks
- Check `"focused_verified"` in `focus_window` / `manage_window(action="focus")` results.
- If `focused_verified=False` or `SendInput` has no effect on an administrative tool (Task Manager, installers, Regedit), the target window is running elevated (UAC) above the MCP server's integrity level — inform the user instead of retrying blindly.

## 3. Recover Missing UIA Controls
- If `observe_ui` misses labels or controls:
  - Set `interactive_only=False` and `max_depth=12` (with `filter_text="..."` or `region=[...]`) to inspect nested `Text`/`Group`/`Custom` containers.
  - Check `include_popups=True` if a context menu or floating palette opened in a separate HWND.
  - Switch to `ocr_screen(compact=True, language="ar-SA,en-US", upscale=1.5)` if the app renders custom/GPU controls with 0 UIA nodes.

## 4. Leave With a Fast Selector Profile
Once verified, summarize the app's stable identifiers (`process_name`, key `automation_id`s, `region` coordinates, and preferred OCR `language`) so subsequent turns execute directly via `desktop_act` selectors without re-inspecting the full tree.
