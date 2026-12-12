# `script-gui` v0.4.0 Reference Recipes

## Selector & Action Shortcuts in `desktop_act`
- **Click by UIA selector**: `{"type": "click", "name": "Export", "control_type": "Button", "process_name": "app.exe", "match_index": 0}`
- **Type into field by ID**: `{"type": "type_text", "automation_id": "txtQuery", "text": "تقرير", "clear_first": true, "press_enter": true}`
- **Slider / numeric control**: `{"type": "uia_set_value", "ref": 12, "value": 75}`
- **Container scroll**: `{"type": "uia_scroll", "ref": 8, "direction": "down", "amount": "large"}`
- **Ensure window + act + observe in 1 round-trip**:
  ```json
  {
    "actions": [
      {"type": "ensure_window", "process_name": "notepad.exe", "app_path": "notepad.exe"},
      {"type": "type_text", "text": "Hello", "press_enter": true}
    ],
    "observe_after": "compact"
  }
  ```

## `observe_ui` Filters & Token Savers
- `region=[x1, y1, x2, y2]` (`region_relative=True` for window-relative coordinates) crops inspection & screenshots to one dialog or panel.
- `control_types=["Button", "Edit"]` restricts tree output to only relevant control classes.
- `diff_from_last=True` returns `"diff": {"added": [...], "removed": [...], "changed": [...]}` vs the previous snapshot of that window.
- `include_popups=True` (default) inspects active context menus (`#32768`) and owned dropdown popups alongside the main window.

## `ocr_screen` & `click_text` Options
- `language="auto"` detects Arabic vs English script in `search_text`; or pass `"ar-SA,en-US"` to fall back cleanly.
- `list_languages=True` lists installed WinRT OCR recognizers without capturing screen.
- `upscale=1.5` or `2.0` sharpens small UI text before OCR while mapping coordinates back to physical screen pixels.
- `compact=True` (default) omits per-word coordinate arrays; pass `include_words=True` only when word boxes are needed.
