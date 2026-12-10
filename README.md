# Script GUI (`script-gui` v0.3.0)

DPI-aware Windows desktop GUI observation and automation MCP server and plugin for Antigravity.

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

### Method 2: Full Antigravity Plugin (MCP + Skill + Rules)

Includes the MCP server plus `plugin/skills/script-gui/SKILL.md` and `plugin/rules/AGENTS.md`.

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
- **UI Automation + Set-of-Mark (`[ref]`)**: Extracts filtered interactive controls (`Button`, `Edit`, `TabItem`, `MenuItem`, etc.), live states (`checked`, `unchecked`, `selected`, `expanded`, `collapsed`, `readonly`, `focused`), and numbered `[ref]` overlays.
- **Persistent WinRT OCR Worker (`ocr_screen`)**: Keeps a warm background Windows OCR session with cached language engines for fast text recognition and coordinate lookup (`en-US`, `ar-SA`, etc.).
- **Batched Execution (`desktop_act`)**: Combines `open_start`, `focus_window`, `click`, `click_text` / `double_click_text` / `right_click_text` / `move_to_text`, `move`, `drag`, `scroll`, `type_text`, `hotkey`, `uia_invoke` / `uia_toggle` / `uia_select` / `uia_expand` / `uia_collapse` / `uia_scroll` / `uia_set_text`, `wait_for` (window, UIA element, or `ocr_text`), and `sleep` in one call.
- **Window Management & Snapping (`manage_window`)**: Focus, minimize, maximize, restore, close, move/resize, launch, and snap windows (`left`, `right`, `top`, `bottom`, `top_left`, `top_right`, `bottom_left`, `bottom_right`, `center`) to monitor `work_area`.
- **Layout-Independent Unicode Input**: Uses Win32 `KEYEVENTF_UNICODE` `SendInput` and clipboard-preserving paste for Arabic, English, and symbols.
- **Guardrails & Audit Log (`get_action_log`)**: Self-protection against targeting `Antigravity` windows (`allow_protected_windows=True` to override), top-left cursor fail-safe, `secret=True` masking, filterable JSONL audit log, and exact `PrintWindow` shadow-border cropping.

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
