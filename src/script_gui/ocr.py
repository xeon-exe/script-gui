"""Built-in Windows WinRT OCR with persistent worker, phrase span matching, and multilingual support."""

from __future__ import annotations

import atexit
import json
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any

from PIL import Image

from .models import Rect

_PS_OCR_WORKER = r"""
$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics, ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Globalization.Language, Windows.Globalization, ContentType=WindowsRuntime]

$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
  $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]

function Await($WinRtTask, $ResultType) {
  $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
  $netTask = $asTask.Invoke($null, @($WinRtTask))
  $netTask.Wait(-1) | Out-Null
  $netTask.Result
}

$engineCache = @{}

function Get-OcrEngine([string]$tag) {
  $key = if ($tag) { $tag } else { 'auto' }
  if ($engineCache.ContainsKey($key)) { return $engineCache[$key] }
  $engine = $null
  if ($tag -and $tag -ne 'auto') {
    $lang = [Windows.Globalization.Language]::new($tag)
    if ([Windows.Media.Ocr.OcrEngine]::IsLanguageSupported($lang)) {
      $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($lang)
    }
  }
  if (-not $engine) {
    $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
  }
  if (-not $engine) {
    throw "No supported Windows OCR engine available for language '$tag'."
  }
  $engineCache[$key] = $engine
  return $engine
}

[Console]::Out.WriteLine('{"ready":true}')
[Console]::Out.Flush()

while ($null -ne ($rawLine = [Console]::In.ReadLine())) {
  $lineTrim = $rawLine.Trim()
  if (-not $lineTrim) { continue }
  if ($lineTrim -eq '{"cmd":"quit"}') { break }
  try {
    $req = $lineTrim | ConvertFrom-Json
    if ($req.cmd -eq 'languages') {
      $langs = @()
      foreach ($l in [Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages) {
        $langs += [ordered]@{ tag = $l.LanguageTag; name = $l.DisplayName }
      }
      $payload = [ordered]@{ ok = $true; languages = $langs }
      [Console]::Out.WriteLine(($payload | ConvertTo-Json -Depth 4 -Compress))
      [Console]::Out.Flush()
      continue
    }

    $resolved = (Resolve-Path ([string]$req.image_path)).Path
    $langTag = [string]$req.language
    $file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($resolved)) ([Windows.Storage.StorageFile])
    $stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
    try {
      $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
      $bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
      try {
        $engine = Get-OcrEngine $langTag
        $ocrResult = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
        $linesOut = @()
        foreach ($line in $ocrResult.Lines) {
          $wordsOut = @()
          foreach ($w in $line.Words) {
            $r = $w.BoundingRect
            $wordsOut += [ordered]@{
              text = $w.Text
              x = [int][Math]::Round($r.X)
              y = [int][Math]::Round($r.Y)
              width = [int][Math]::Round($r.Width)
              height = [int][Math]::Round($r.Height)
            }
          }
          $linesOut += [ordered]@{
            text = $line.Text
            words = $wordsOut
          }
        }
        $payload = [ordered]@{
          ok = $true
          language = $engine.RecognizerLanguage.LanguageTag
          text = $ocrResult.Text
          lines = $linesOut
        }
        [Console]::Out.WriteLine(($payload | ConvertTo-Json -Depth 6 -Compress))
      } finally {
        $bitmap.Dispose()
      }
    } finally {
      $stream.Dispose()
    }
  } catch {
    $errPayload = [ordered]@{ ok = $false; error = $_.Exception.Message }
    [Console]::Out.WriteLine(($errPayload | ConvertTo-Json -Depth 3 -Compress))
  }
  [Console]::Out.Flush()
}
"""


class _OcrWorker:
    """Thread-safe persistent PowerShell WinRT OCR worker avoiding cold-start overhead."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._script_dir: tempfile.TemporaryDirectory[str] | None = None
        self._cached_languages: list[dict[str, str]] | None = None

    def _ensure_started(self) -> subprocess.Popen[str]:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc

        self._cleanup_proc()
        self._script_dir = tempfile.TemporaryDirectory(prefix="script_gui_ocr_worker_")
        ps_file = Path(self._script_dir.name) / "ocr_worker.ps1"
        ps_file.write_text(_PS_OCR_WORKER, encoding="utf-8")

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.Popen(
            [
                "powershell",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(ps_file),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
            creationflags=creationflags,
        )
        assert proc.stdout is not None
        ready_line = proc.stdout.readline().strip()
        if not ready_line or '"ready":true' not in ready_line:
            stderr_msg = proc.stderr.read().strip() if proc.stderr else ""
            proc.kill()
            raise RuntimeError(f"Failed to start Windows OCR worker: {stderr_msg or ready_line}")
        self._proc = proc
        return proc

    def _cleanup_proc(self) -> None:
        if self._proc is not None:
            try:
                if self._proc.poll() is None and self._proc.stdin is not None:
                    self._proc.stdin.write('{"cmd":"quit"}\n')
                    self._proc.stdin.flush()
                    self._proc.wait(timeout=1.5)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None
        if self._script_dir is not None:
            try:
                self._script_dir.cleanup()
            except Exception:
                pass
            self._script_dir = None

    def shutdown(self) -> None:
        """Terminate persistent worker cleanly."""
        with self._lock:
            self._cleanup_proc()
            self._cached_languages = None

    def _send_request(self, req_obj: dict[str, Any]) -> dict[str, Any]:
        req_line = json.dumps(req_obj, ensure_ascii=False)
        with self._lock:
            last_err: Exception | None = None
            for _attempt in range(2):
                try:
                    proc = self._ensure_started()
                    assert proc.stdin is not None and proc.stdout is not None
                    proc.stdin.write(req_line + "\n")
                    proc.stdin.flush()
                    resp_line = proc.stdout.readline().strip()
                    if not resp_line:
                        raise RuntimeError("Windows OCR worker closed stream unexpectedly.")
                    json_start = resp_line.find("{")
                    if json_start > 0:
                        resp_line = resp_line[json_start:]
                    parsed = json.loads(resp_line)
                    if not parsed.get("ok"):
                        raise RuntimeError(f"Windows OCR failed: {parsed.get('error', 'unknown error')}")
                    return parsed
                except Exception as exc:
                    last_err = exc
                    self._cleanup_proc()
            assert last_err is not None
            raise last_err

    def recognize(self, image_path: Path, language: str) -> dict[str, Any]:
        """Run OCR via persistent worker, restarting once transparently on pipe failure."""
        return self._send_request({"image_path": str(image_path), "language": language})

    def list_languages(self) -> list[dict[str, str]]:
        """Return installed Windows OCR recognizer languages (cached)."""
        if self._cached_languages is not None:
            return list(self._cached_languages)
        parsed = self._send_request({"cmd": "languages"})
        langs = [
            {"tag": str(item.get("tag", "")), "name": str(item.get("name", ""))}
            for item in parsed.get("languages", [])
        ]
        self._cached_languages = langs
        return list(langs)


_WORKER = _OcrWorker()
atexit.register(_WORKER.shutdown)


def shutdown_ocr_worker() -> None:
    """Explicitly stop the background Windows OCR worker process."""
    _WORKER.shutdown()


def list_ocr_languages() -> list[dict[str, str]]:
    """Return available Windows WinRT OCR recognizer languages."""
    return _WORKER.list_languages()


def _contains_arabic(text: str) -> bool:
    return any("\u0600" <= ch <= "\u06FF" or "\u0750" <= ch <= "\u077F" for ch in text)


_ARABIC_NORM_TABLE = str.maketrans(
    {
        "أ": "ا",
        "إ": "ا",
        "آ": "ا",
        "ٱ": "ا",
        "ى": "ي",
        "\u0640": "",
    }
)


def _normalize_for_match(text: str, case_sensitive: bool) -> str:
    out = text if case_sensitive else text.lower()
    if _contains_arabic(out):
        out = "".join(ch for ch in out if not ("\u064B" <= ch <= "\u065F" or ch == "\u0670"))
        out = out.translate(_ARABIC_NORM_TABLE)
    return " ".join(out.split())


def _format_bidi_line_text(words_out: list[dict[str, Any]], fallback_text: str) -> str:
    """Fix WinRT OCR's visual left-to-right word ordering for RTL Arabic word runs."""
    if not words_out or not any(_contains_arabic(str(w["text"])) for w in words_out):
        return fallback_text

    tokens = [str(w["text"]) for w in words_out]
    if all(_contains_arabic(t) or not any(c.isalnum() for c in t) for t in tokens):
        return " ".join(reversed(tokens))

    out: list[str] = []
    ar_run: list[str] = []
    for tok in tokens:
        if _contains_arabic(tok):
            ar_run.append(tok)
        else:
            if ar_run:
                out.extend(reversed(ar_run))
                ar_run.clear()
            out.append(tok)
    if ar_run:
        out.extend(reversed(ar_run))
    return " ".join(out)


def _resolve_language_candidates(language: str, search_text: str) -> list[str]:
    """Expand comma-separated tags or 'auto' into an ordered candidate language list."""
    raw = (language or "en-US").strip()
    if "," in raw:
        parts = [p.strip() for p in raw.split(",") if p.strip()]
        return parts or ["en-US"]

    if raw.lower() != "auto":
        return [raw]

    try:
        installed = [item["tag"] for item in list_ocr_languages() if item.get("tag")]
    except Exception:
        installed = []
    if not installed:
        return ["ar-SA", "en-US"] if _contains_arabic(search_text) else ["en-US", "ar-SA"]

    if _contains_arabic(search_text):
        ar_first = [t for t in installed if t.lower().startswith("ar")]
        others = [t for t in installed if t not in ar_first]
        return ar_first + others

    en_first = [t for t in installed if t.lower().startswith("en")]
    others = [t for t in installed if t not in en_first]
    return en_first + others


def _find_word_span_matches(
    words_out: list[dict[str, Any]],
    needle: str,
    case_sensitive: bool,
) -> list[dict[str, Any]]:
    """Find minimal contiguous word-span matches (handling both LTR and RTL Arabic word order)."""
    if not needle or not words_out:
        return []

    norm_needle = _normalize_for_match(needle, case_sensitive=case_sensitive)
    compact_needle = norm_needle.replace(" ", "")
    n = len(words_out)
    hits: list[dict[str, Any]] = []
    used_until = -1

    def _span_matches(sub: list[dict[str, Any]], rtl_reverse: bool) -> tuple[bool, list[dict[str, Any]]]:
        ordered = list(reversed(sub)) if rtl_reverse else sub
        joined_space = " ".join(
            _normalize_for_match(str(w["text"]), case_sensitive=case_sensitive) for w in ordered
        )
        joined_tight = joined_space.replace(" ", "")
        ok = norm_needle in joined_space or (len(compact_needle) >= 2 and compact_needle in joined_tight)
        return ok, ordered

    def _scan(rtl_reverse: bool) -> None:
        nonlocal used_until
        for start in range(n):
            if start <= used_until:
                continue
            for end in range(start, n):
                ok, _ = _span_matches(words_out[start : end + 1], rtl_reverse)
                if not ok:
                    continue
                tight_start = start
                while tight_start < end:
                    ok_inner, _ = _span_matches(words_out[tight_start + 1 : end + 1], rtl_reverse)
                    if ok_inner:
                        tight_start += 1
                    else:
                        break
                span = words_out[tight_start : end + 1]
                _, ordered = _span_matches(span, rtl_reverse)
                x1 = min(int(w["rect"][0]) for w in span)
                y1 = min(int(w["rect"][1]) for w in span)
                x2 = max(int(w["rect"][2]) for w in span)
                y2 = max(int(w["rect"][3]) for w in span)
                hits.append(
                    {
                        "text": " ".join(str(w["text"]) for w in ordered),
                        "rect": [x1, y1, x2, y2],
                        "center": [(x1 + x2) // 2, (y1 + y2) // 2],
                    }
                )
                used_until = end
                break

    _scan(rtl_reverse=False)
    if not hits and (_contains_arabic(needle) or any(_contains_arabic(str(w["text"])) for w in words_out)):
        used_until = -1
        _scan(rtl_reverse=True)
    return hits


def _map_ocr_payload(
    parsed: dict[str, Any],
    origin: Rect | None,
    needle: str,
    case_sensitive: bool,
    scale_inv: float,
    requested_lang: str,
) -> dict[str, Any]:
    offset_x = origin.left if origin else 0
    offset_y = origin.top if origin else 0

    lines_out: list[dict[str, Any]] = []
    matches: list[dict[str, Any]] = []

    for line in parsed.get("lines", []):
        words_out: list[dict[str, Any]] = []
        min_x = 10**9
        min_y = 10**9
        max_x = -10**9
        max_y = -10**9

        for w in line.get("words", []):
            wx = int(round(int(w["x"]) * scale_inv)) + offset_x
            wy = int(round(int(w["y"]) * scale_inv)) + offset_y
            ww = max(1, int(round(int(w["width"]) * scale_inv)))
            wh = max(1, int(round(int(w["height"]) * scale_inv)))
            wcx = wx + ww // 2
            wcy = wy + wh // 2
            min_x = min(min_x, wx)
            min_y = min(min_y, wy)
            max_x = max(max_x, wx + ww)
            max_y = max(max_y, wy + wh)

            words_out.append(
                {
                    "text": str(w["text"]),
                    "rect": [wx, wy, wx + ww, wy + wh],
                    "center": [wcx, wcy],
                }
            )

        raw_line_text = str(line.get("text", ""))
        line_text = _format_bidi_line_text(words_out, raw_line_text)
        line_rect = [min_x, min_y, max_x, max_y] if words_out else [offset_x, offset_y, offset_x, offset_y]
        line_center = (
            [(min_x + max_x) // 2, (min_y + max_y) // 2] if words_out else [offset_x, offset_y]
        )
        lines_out.append(
            {
                "text": line_text,
                "rect": line_rect,
                "center": line_center,
                "words": words_out,
            }
        )

        if needle:
            span_hits = _find_word_span_matches(words_out, needle=needle, case_sensitive=case_sensitive)
            if span_hits:
                matches.extend(span_hits)
            else:
                hay_l = _normalize_for_match(line_text, case_sensitive=case_sensitive)
                norm_n = _normalize_for_match(needle, case_sensitive=case_sensitive)
                if norm_n in hay_l:
                    matches.append({"text": line_text, "rect": line_rect, "center": line_center})

    if matches:
        matches.sort(key=lambda m: (m["center"][1], m["center"][0]))

    full_text = "\n".join(line["text"] for line in lines_out) if lines_out else parsed.get("text", "")
    result: dict[str, Any] = {
        "language": parsed.get("language", requested_lang),
        "text": full_text,
        "origin": {"left": offset_x, "top": offset_y},
        "lines": lines_out,
    }
    if needle:
        result["matches"] = matches
    return result


def format_ocr_compact(ocr_res: dict[str, Any], include_words: bool = False) -> dict[str, Any]:
    """Produce a token-compact OCR payload using 1-line summaries unless words are requested."""
    compact_lines = [
        f"[{idx}] {line['text']!r} @({line['center'][0]},{line['center'][1]})"
        for idx, line in enumerate(ocr_res.get("lines", []), start=1)
        if line.get("text", "").strip()
    ]
    out: dict[str, Any] = {
        "language": ocr_res.get("language", ""),
        "origin": ocr_res.get("origin", {}),
        "line_count": len(compact_lines),
        "lines": compact_lines,
    }
    if "text" in ocr_res:
        out["text"] = ocr_res["text"]
    if "matches" in ocr_res:
        out["matches"] = ocr_res["matches"]
    if include_words:
        out["raw_lines"] = ocr_res.get("lines", [])
    if "window" in ocr_res:
        out["window"] = ocr_res["window"]
    return out


def run_ocr_on_image(
    image: Image.Image,
    origin: Rect | None = None,
    language: str = "en-US",
    search_text: str = "",
    case_sensitive: bool = False,
    upscale: float = 1.0,
) -> dict[str, Any]:
    """Run Windows WinRT OCR on `image` and map results back to screen coordinates."""
    raw_needle = search_text.strip()
    needle = raw_needle if case_sensitive else raw_needle.lower()

    factor = max(1.0, min(float(upscale), 3.0))
    ocr_img = image
    if factor > 1.01:
        new_w = max(1, int(round(image.width * factor)))
        new_h = max(1, int(round(image.height * factor)))
        ocr_img = image.resize((new_w, new_h), Image.Resampling.LANCZOS)
    scale_inv = 1.0 / factor

    candidates = _resolve_language_candidates(language, raw_needle)
    best_result: dict[str, Any] | None = None

    with tempfile.TemporaryDirectory(prefix="script_gui_ocr_") as tmpdir:
        img_file = Path(tmpdir) / "crop.bmp"
        ocr_img.convert("RGB").save(img_file, format="BMP")

        for lang_tag in candidates:
            parsed = _WORKER.recognize(img_file, language=lang_tag)
            mapped = _map_ocr_payload(
                parsed,
                origin=origin,
                needle=needle,
                case_sensitive=case_sensitive,
                scale_inv=scale_inv,
                requested_lang=lang_tag,
            )
            if best_result is None or (not best_result.get("text") and mapped.get("text")):
                best_result = mapped
            if needle:
                if mapped.get("matches"):
                    return mapped
            elif len(candidates) == 1 or mapped.get("text", "").strip():
                return mapped

    assert best_result is not None
    return best_result
