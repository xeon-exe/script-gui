---
name: desktop-workflow
description: >-
  Orchestrate complex, multi-window, or long-running Windows desktop workflows
  using script-gui (cross-app data transfer, multi-page forms, OS File/Save
  dialogs, context menus, batch loops, and user-takeover recovery). Use when a desktop
  task spans multiple apps, dialogs, or more than 4 sequential steps.
---

# Complex Multi-Window Desktop Workflow

Follow this disciplined state-machine so long desktop tasks stay fast, accurate, and token-lean.

## 1. Stage the Workspace & Start Blue Cursor Session
1. Call `manage_window(action="cursor_on")` so the blue AI pointer stays active continuously across all steps (and always call `manage_window(action="cursor_off")` or `keep_cursor_active=False` on your final action).
2. Call `list_windows(compact=True, include_minimized=True)` once to map open windows and monitors.
3. For two-app workflows (e.g., copying data from App A to App B), snap them side by side in advance (`snap_position="left"` and `"right"`, or across monitors via `monitor=0` / `1`).

## 2. Execute in Checkpointed Batches
- Group 3–8 deterministic actions into a single `desktop_act` call ending with `wait_for(...)` and `observe_after="compact"`.
- Keep `stop_on_error=True` (default) when later steps depend on earlier state; inspect `results` and `observation` before building the next batch.

## 3. Handle Tricky Native Patterns Cleanly
- **File Open / Save As Dialogs**: After triggering Save/Open, wait with `wait_for(element_name="File name")` (or `control_type="Edit"`), then target the path Edit box directly with `type_text(..., clear_first=True, mode="paste", press_enter=True)` instead of clicking through folders manually.
- **Context Menus & Dropdowns**: After `right_click` or clicking a dropdown trigger, keep `include_popups=True` (default) in `observe_ui(compact=True)` — menu items appear at the top of `elements` with `[ref]` IDs pointing to the popup HWND.
- **Scroll-and-Find Loops**: When target items are off-screen in a list/table, use `uia_scroll(ref=..., direction="down", amount="large")` followed by `observe_ui(diff_from_last=True, include_screenshot=False)` so you only inspect newly surfaced items.

## 4. Recover Cleanly from User Takeover (`user_interruptions`)
- If `desktop_act` returns `"user_interruptions" > 0`, the user clicked the mouse during execution and took temporary control before the 5-second idle auto-resume.
- Verify `observation` (or run one `observe_ui(include_screenshot=False)`) to confirm the user did not manually finish, cancel, or switch tabs before continuing remaining steps.
