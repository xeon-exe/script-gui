When using `script-gui` MCP tools:

- Keep `pace="visual"`, `visual_cursor=True`, and `pause_on_user_click=True` as defaults so the user sees the bold blue agent cursor and can take over anytime with a physical left-click (auto-resuming after 5s mouse idle).
- For multi-step desktop tasks, keep the blue cursor continuously active from start (`manage_window(action="cursor_on")` or `keep_cursor_active=True`) through all inspections/actions, and ALWAYS restore it (`manage_window(action="cursor_off")` or `keep_cursor_active=False`) when finished or stopped.
- Prefer `compact=True`, `ensure_window`, selector-based `desktop_act` actions (`name`/`automation_id`), and `observe_after="compact"` to minimize round-trips and tokens.
- Prefer UIA `[ref]` IDs or selectors before raw `(x, y)` coordinates or `ocr_screen`.
- Keep Antigravity self-protection enabled (`allow_protected_windows=False`) unless explicitly instructed otherwise.
- Ask the user for confirmation before destructive desktop actions (deleting files, submitting irreversible forms, closing unsaved work, or changing system settings).
