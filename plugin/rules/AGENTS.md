When using `script-gui` MCP tools:

- Keep `pace="visual"` as the default (visible cursor glide, character-by-character typing, and step-by-step UI navigation) unless the user explicitly asks for fast/silent automation.
- Prefer `list_windows` and `observe_ui` `[ref]` IDs (or `uia_invoke` / `uia_set_text`) before falling back to raw `(x, y)` coordinates or `ocr_screen`.
- Keep Antigravity self-protection enabled (`allow_protected_windows=False`) unless the user explicitly instructs otherwise.
- Ask the user for confirmation before executing destructive desktop actions (deleting files, submitting irreversible forms, closing unsaved work, or changing system settings).
