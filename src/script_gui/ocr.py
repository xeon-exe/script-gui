"""Built-in Windows WinRT OCR with persistent worker and screen coordinate mapping."""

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

    def recognize(self, image_path: Path, language: str) -> dict[str, Any]:
        """Run OCR via persistent worker, restarting once transparently on pipe failure."""
        req_line = json.dumps(
            {"image_path": str(image_path), "language": language},
            ensure_ascii=False,
        )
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


_WORKER = _OcrWorker()
atexit.register(_WORKER.shutdown)


def shutdown_ocr_worker() -> None:
    """Explicitly stop the background Windows OCR worker process."""
    _WORKER.shutdown()


def run_ocr_on_image(
    image: Image.Image,
    origin: Rect | None = None,
    language: str = "en-US",
    search_text: str = "",
    case_sensitive: bool = False,
) -> dict[str, Any]:
    """Run Windows WinRT OCR on `image` and map results back to screen coordinates."""
    offset_x = origin.left if origin else 0
    offset_y = origin.top if origin else 0
    raw_needle = search_text.strip()
    needle = raw_needle if case_sensitive else raw_needle.lower()

    with tempfile.TemporaryDirectory(prefix="script_gui_ocr_") as tmpdir:
        img_file = Path(tmpdir) / "crop.png"
        image.save(img_file, format="PNG")
        parsed = _WORKER.recognize(img_file, language=language)

    lines_out: list[dict[str, Any]] = []
    matches: list[dict[str, Any]] = []
    for line in parsed.get("lines", []):
        words_out: list[dict[str, Any]] = []
        min_x = 10**9
        min_y = 10**9
        max_x = -10**9
        max_y = -10**9

        for w in line.get("words", []):
            wx = int(w["x"]) + offset_x
            wy = int(w["y"]) + offset_y
            ww = int(w["width"])
            wh = int(w["height"])
            wcx = wx + ww // 2
            wcy = wy + wh // 2
            min_x = min(min_x, wx)
            min_y = min(min_y, wy)
            max_x = max(max_x, wx + ww)
            max_y = max(max_y, wy + wh)

            w_text = str(w["text"])
            w_entry = {
                "text": w_text,
                "rect": [wx, wy, wx + ww, wy + wh],
                "center": [wcx, wcy],
            }
            words_out.append(w_entry)
            hay_w = w_text if case_sensitive else w_text.lower()
            if needle and needle in hay_w:
                matches.append(w_entry)

        line_text = str(line.get("text", ""))
        line_rect = [min_x, min_y, max_x, max_y] if words_out else [offset_x, offset_y, offset_x, offset_y]
        line_center = (
            [(min_x + max_x) // 2, (min_y + max_y) // 2] if words_out else [offset_x, offset_y]
        )
        line_entry = {
            "text": line_text,
            "rect": line_rect,
            "center": line_center,
            "words": words_out,
        }
        lines_out.append(line_entry)
        hay_l = line_text if case_sensitive else line_text.lower()
        if needle and needle in hay_l and not any(m["text"] == line_text for m in matches):
            matches.append({"text": line_text, "rect": line_rect, "center": line_center})

    if matches:
        matches.sort(key=lambda m: (m["center"][1], m["center"][0]))

    result: dict[str, Any] = {
        "language": parsed.get("language", language),
        "text": parsed.get("text", ""),
        "origin": {"left": offset_x, "top": offset_y},
        "lines": lines_out,
    }
    if needle:
        result["matches"] = matches
    return result
