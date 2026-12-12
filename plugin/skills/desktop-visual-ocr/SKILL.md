---
name: desktop-visual-ocr
description: >-
  Automate Windows applications where UI Automation exposes zero or incomplete controls
  (games, custom Canvas/OpenGL/DirectX apps, legacy Win32/Java UIs, or bilingual Arabic
  and English interfaces) using script-gui OCR, region scoping, upscaling, and
  visual stability waits. Use whenever observe_ui returns few/no elements or targets Arabic/canvas text.
---

# Visual, Canvas & Multilingual OCR Automation

Use this workflow when UIA cannot see controls cleanly or when operating on Arabic/English mixed screens.

## 1. Scope & Languages First
1. Check installed languages once with `ocr_screen(list_languages=True)` if unsure whether `ar-SA` or `en-US` is present.
2. For Arabic or mixed Arabic/English targets, pass `language="ar-SA,en-US"` or `language="auto"` (when `search_text` contains Arabic, `"auto"` prioritizes Arabic first).
3. Always narrow the surface with `region=[left, top, right, bottom]` (`region_relative=True` relative to window) whenever acting repeatedly inside a sidebar, HUD, or dialog — this speeds up OCR and cuts output tokens drastically.

## 2. High-Accuracy Text Targeting (`click_text` & `upscale`)
- Prefer direct `desktop_act` OCR actions (`click_text`, `double_click_text`, `right_click_text`, `move_to_text`) with multi-word phrases (e.g. `"Save As"`, `"تصدير الملف"`) — v0.4.0 matches the exact contiguous word span center rather than the full line.
- For small (<11px) or thin fonts, pass `upscale=1.5` or `2.0`.
- When the same label appears multiple times on screen, first inspect with `ocr_screen(compact=True, search_text="...")` and pass `match_index` (sorted top-to-bottom, left-to-right).

## 3. Waiting & Visual Fallback Discipline
- Use `wait_for(ocr_text="...", language="ar-SA,en-US")` for text readiness, or `wait_for(visual_stable_ms=600)` / `wait_for(visual_change=True)` for loading bars and animations without text.
- Only attach a screenshot (`observe_ui(include_screenshot=True)`) when OCR misses icons/graphics with no text. Before clicking visual coordinates from a resized screenshot, multiply by `screenshot.image_scale.x` and `screenshot.image_scale.y`.
