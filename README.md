# Script GUI (`script-gui` v0.4.0)

High-speed, DPI-aware Windows desktop GUI observation and automation MCP server and plugin for Antigravity.

## What's New in v0.4.0

- **Distinct Blue Agent Cursor (`visual_cursor=True` & Continuous `cursor_on`/`cursor_off`)**: Dynamically renders and applies a high-contrast electric-blue AI pointer via Win32 `SetSystemCursor` while automating (`desktop_act`, or continuously across multi-step sessions via `manage_window(action="cursor_on")` / `keep_cursor_active=True`), and automatically restores normal Windows cursors (`SPI_SETCURSORS`) on completion, idle TTL, errors, fail-safe, or user pause.
- **Left-Click User Takeover & 5s Auto-Resume (`pause_on_user_click=True`)**: Uses a Win32 `WH_MOUSE_LL` hook stamped against `SCRIPT_GUI_EXTRA_INFO` to distinguish real physical user input from synthetic `SendInput` events. Left-clicking immediately hands back the normal cursor and pauses automation until the mouse stays idle for 5 seconds (`resume_idle_seconds=5.0`), releasing active drags cleanly before yielding.
- **10x Faster UIA (`IUIAutomationCacheRequest`) & Non-Evicting `wait_for`**: Caches thread-local COM STA clients and fetches element properties, live states, and patterns in a single COM cache pass, while keeping `wait_for` lookups from evicting `GLOBAL_REF_STORE`.
- **Token-Compact Payloads & Fewer LLM Round-Trips**:
  - `desktop_act(observe_after="compact"|"ocr")` returns the post-action UI state in the same response.
  - Selector-based `desktop_act` actions (`click`, `double_click`, `right_click`, `type_text`, `uia_*`) accept `name`, `automation_id`, or `control_type` directly without a prior `observe_ui` call.
  - `ensure_window` (`manage_window(action="ensure")` / `desktop_act`) focuses an open window or launches and waits for it in 1 call.
  - `list_windows(compact=True)` and `ocr_screen(compact=True)` default to 1-line summaries; empty UIA labels fall back to `HelpText` or direct child text; `observe_ui` supports `region`, `control_types`, and `diff_from_last=True`.
- **OCR Speed & Multilingual Accuracy**: Uncompressed BMP pipeline, frame-diff OCR skip during `wait_for`, contiguous word-span matching for multi-word LTR and RTL Arabic phrases, `list_languages=True`, `"auto"` / comma-separated fallback (`"ar-SA,en-US"`), and `upscale`.
- **Expanded UIA, Clipboard & Multi-Monitor Control**: Pattern-backed `Custom`/`Group`/`Pane`/`ToolBar` detection, active popup/context-menu capture (`include_popups=True`), `uia_set_value` (`RangeValuePattern`), directional `uia_scroll` (`ScrollPattern`), `process_name` targeting across tools, multi-monitor `snap(monitor=...)`, clipboard non-text/image preservation in `paste` mode, `focus_window` verification fallback, and `wait_for(element_state=..., visual_stable_ms=..., visual_change=...)`.
- **Bundled Specialized Plugin Skills & MIT License**: Adds `desktop-workflow`, `desktop-visual-ocr`, `desktop-debug`, and `script-gui/references/tool-recipes.md`, plus an [MIT License](LICENSE).

## Install in Antigravity

### Method 1: MCP Server Only (via `uvx`)

Fastest setup if you only need the desktop GUI MCP tools without bundling the plugin skills and rules.

Open **Additional Options (...) > MCP Servers** in Antigravity (or edit `~/.gemini/config/mcp_config.json`) and add:

```json
{
  "mcpServers": {
    "script-gui": {
      "command": "uvx",
      "args": [
        "--from",
        "git+https://github.com/xeon-exe/script-gui",
        "script-gui"
      ],
      "env": {
        "PYTHONUTF8": "1"
      }
    }
  }
}
```

### Method 2: Full Antigravity Plugin (MCP + Skills + Rules)

Includes the MCP server plus the plugin rules (`plugin/rules/AGENTS.md`) and 4 skills (`script-gui` with `references/tool-recipes.md`, `desktop-workflow`, `desktop-visual-ocr`, and `desktop-debug`).

**Option A — Automated script (PowerShell):**

```powershell
git clone https://github.com/xeon-exe/script-gui.git
cd script-gui
.\install.ps1
```

To install scoped to a single workspace instead of globally, pass `-WorkspacePath`:

```powershell
.\install.ps1 -WorkspacePath C:\path\to\your\project
```

**Option B — Manual steps:**

1. Install the `script-gui` command globally:

   ```powershell
   uv tool install git+https://github.com/xeon-exe/script-gui
   ```

2. Copy the `plugin/` directory from this repository to one of Antigravity's plugin roots:
   - Global (all projects): `%USERPROFILE%\.gemini\config\plugins\script-gui\`
   - Workspace-only: `<project-root>\.agents\plugins\script-gui\`
3. Reload plugins or restart Antigravity to activate **Script GUI**.

## Features

- **Unified Per-Monitor DPI Awareness v2**: Coordinates from `mss`, `PrintWindow`, Windows UI Automation, and Win32 `SendInput` share one physical pixel space.
- **High-Speed UI Automation (`IUIAutomationCacheRequest`) + Set-of-Mark (`[ref]`)**: Extracts interactive & pattern-backed controls, active popups/menus, live states (`checked`, `unchecked`, `selected`, `expanded`, `collapsed`, `readonly`, `focused`), and numbered `[ref]` overlays.
- **Distinct Blue Cursor & Cooperative User Takeover**: Shows an unmistakable blue AI cursor during automation and pauses automatically whenever you physically left-click, resuming only after 5 seconds of mouse idle.
- **Persistent WinRT OCR Worker (`ocr_screen`)**: Warm background Windows OCR session with `ar-SA`/`en-US` multilingual support, BiDi RTL word-span matching, `upscale`, `region` cropping, and compact output.
- **Batched Execution (`desktop_act`)**: Combines `ensure_window`, `open_start`, `focus_window`, `click`/`double_click`/`right_click` (by `ref`, UIA selector, or `(x, y)`), `click_text` / `move_to_text`, `move`, `drag`, `scroll`, `type_text`, `hotkey`, `uia_*`, `wait_for`, and `sleep`, with optional `observe_after="compact"|"ocr"` in one call.
- **Window Management & Snapping (`manage_window`)**: `ensure`, `focus` (with verification fallback), `minimize`, `maximize`, `restore`, `close`, `move_resize`, `launch`, `cursor_on`/`cursor_off`, and multi-monitor `snap`.
- **Layout-Independent Unicode Input**: Win32 `KEYEVENTF_UNICODE` `SendInput` and format-preserving clipboard paste for Arabic, English, and symbols.
- **Guardrails & Audit Log (`get_action_log`)**: Antigravity self-protection (`allow_protected_windows=True` to override), top-left cursor fail-safe, `secret=True` masking, filterable JSONL audit log, and `PrintWindow` shadow-border cropping.

## Local Development & Running Tests

```powershell
uv sync
.venv\Scripts\pytest.exe -v
```

Run the MCP server directly over stdio:

```powershell
.venv\Scripts\python.exe -m script_gui.server
```

## Environment Variables

- `SCRIPT_GUI_LOG_PATH`: Custom path for the JSONL audit log (`actions.jsonl`).
- `SCRIPT_GUI_ALLOW_ANTIGRAVITY`: Set to `1` or `true` to disable Antigravity self-protection by default.
- `SCRIPT_GUI_VISUAL_CURSOR`: Set to `0` or `false` to disable the blue agent system cursor indicator.
- `SCRIPT_GUI_USER_TAKEOVER`: Set to `0` or `false` to disable physical left-click pause/resume takeover detection.

## License

Licensed under the [MIT License](LICENSE).
