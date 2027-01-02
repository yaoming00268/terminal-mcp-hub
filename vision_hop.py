from __future__ import annotations

import hashlib
import os
import re
import shutil
import struct
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from config import AppConfig
from file_queue import discover_gemini_mounted_folders

SUPPORTED_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"}
VISION_SUBDIR = "vision"


def _ensure_gitignore(hub_dir: Path, enabled: bool = True) -> None:
    if not enabled:
        return
    try:
        hub_dir.mkdir(parents=True, exist_ok=True)
        gi = hub_dir / ".gitignore"
        if not gi.exists():
            gi.write_text("*\n", encoding="utf-8")
    except OSError:
        pass


def sanitize_filename(name: str, default_ext: str = ".png") -> str:
    raw = os.path.basename((name or "").strip())
    raw = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", raw).strip(" .")
    if not raw or raw in (".", ".."):
        raw = f"vision_{int(time.time() * 1000)}{default_ext}"
    stem, ext = os.path.splitext(raw)
    if not stem:
        stem = f"vision_{int(time.time() * 1000)}"
    if ext.lower() not in SUPPORTED_IMAGE_EXTS:
        ext = default_ext
    return f"{stem[:96]}{ext.lower()}"


def _probe_jpeg_size(data: bytes) -> Tuple[Optional[int], Optional[int]]:
    """Parse JPEG SOF marker dimensions without Pillow."""
    if len(data) < 4 or data[:2] != b"\xff\xd8":
        return None, None
    i = 2
    n = len(data)
    sof_markers = {
        0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
        0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF,
    }
    while i + 4 <= n:
        if data[i] != 0xFF:
            i += 1
            continue
        while i < n and data[i] == 0xFF:
            i += 1
        if i >= n:
            break
        marker = data[i]
        i += 1
        if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
            continue
        if i + 2 > n:
            break
        seg_len = struct.unpack(">H", data[i : i + 2])[0]
        if seg_len < 2 or i + seg_len > n:
            break
        if marker in sof_markers and seg_len >= 7:
            h, w = struct.unpack(">HH", data[i + 3 : i + 7])
            return int(w), int(h)
        i += seg_len
    return None, None


def _probe_webp_size(data: bytes) -> Tuple[Optional[int], Optional[int]]:
    """Parse WEBP (VP8 / VP8L / VP8X) dimensions without Pillow."""
    if len(data) < 30 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return None, None
    chunk = data[12:16]
    if chunk == b"VP8X" and len(data) >= 30:
        w = 1 + int.from_bytes(data[24:27], "little")
        h = 1 + int.from_bytes(data[27:30], "little")
        return w, h
    if chunk == b"VP8L" and len(data) >= 25 and data[20] == 0x2F:
        bits = int.from_bytes(data[21:25], "little")
        w = (bits & 0x3FFF) + 1
        h = ((bits >> 14) & 0x3FFF) + 1
        return w, h
    if chunk == b"VP8 " and len(data) >= 30 and data[23:26] == b"\x9d\x01\x2a":
        w, h = struct.unpack("<HH", data[26:30])
        return int(w & 0x3FFF), int(h & 0x3FFF)
    return None, None


def _probe_image_size(path: Path) -> Tuple[Optional[int], Optional[int]]:
    """Return (width, height) using Pillow if available, else lightweight header inspection."""
    try:
        from PIL import Image  # type: ignore

        with Image.open(path) as im:
            return int(im.width), int(im.height)
    except Exception:
        pass

    try:
        with path.open("rb") as fh:
            head = fh.read(65536)
        # PNG: 8-byte sig + 4-byte len + 'IHDR' + 4-byte width + 4-byte height
        if len(head) >= 24 and head[:8] == b"\x89PNG\r\n\x1a\n" and head[12:16] == b"IHDR":
            w, h = struct.unpack(">II", head[16:24])
            return int(w), int(h)
        # GIF: GIF87a/GIF89a + 2-byte LE width + 2-byte LE height
        if len(head) >= 10 and head[:6] in (b"GIF87a", b"GIF89a"):
            w, h = struct.unpack("<HH", head[6:10])
            return int(w), int(h)
        # BMP: 'BM' + ... + 4-byte LE width/height at offset 18
        if len(head) >= 26 and head[:2] == b"BM":
            w, h = struct.unpack("<ii", head[18:26])
            return abs(int(w)), abs(int(h))
        # JPEG: scan SOF marker
        if len(head) >= 4 and head[:2] == b"\xff\xd8":
            return _probe_jpeg_size(head)
        # WEBP: RIFF....WEBP
        if len(head) >= 30 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
            return _probe_webp_size(head)
    except Exception:
        pass
    return None, None


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _match_mounted_folder(target: Path, mounted: List[Path]) -> Optional[Path]:
    try:
        rt = target.resolve()
    except OSError:
        rt = target
    for mp in mounted:
        try:
            rmp = mp.resolve()
        except OSError:
            continue
        if rt == rmp or rmp in rt.parents:
            return rmp
    return None


def resolve_staging_dir(
    dest_dir: Optional[str],
    queue_workspace: Optional[str],
    cfg: AppConfig,
    *,
    create: bool = True,
) -> Tuple[Path, Optional[Path]]:
    """Resolve the staging directory and return (staging_dir, matched_mounted_root)."""
    mounted = discover_gemini_mounted_folders()

    if dest_dir and dest_dir.strip():
        chosen = Path(dest_dir.strip()).expanduser().resolve()
    elif queue_workspace and queue_workspace.strip():
        ws = Path(queue_workspace.strip()).expanduser().resolve()
        chosen = (ws / VISION_SUBDIR) if ws.name.lower() == ".terminal_hub" else (ws / ".terminal_hub" / VISION_SUBDIR)
    elif mounted:
        # Prefer a non-.terminal_hub connected workspace folder if available, else the first mounted folder.
        preferred = next((m for m in mounted if m.name.lower() != ".terminal_hub"), mounted[0])
        chosen = (
            preferred / VISION_SUBDIR
            if preferred.name.lower() == ".terminal_hub"
            else preferred / ".terminal_hub" / VISION_SUBDIR
        )
    else:
        chosen = cfg.effective_queue_dir() / VISION_SUBDIR

    if create:
        chosen.mkdir(parents=True, exist_ok=True)
        if chosen.parent.name.lower() == ".terminal_hub":
            _ensure_gitignore(chosen.parent, enabled=getattr(cfg, "auto_gitignore_queue", True))
        elif chosen.name.lower() == ".terminal_hub":
            _ensure_gitignore(chosen, enabled=getattr(cfg, "auto_gitignore_queue", True))

    matched = _match_mounted_folder(chosen, mounted)
    return chosen, matched


def _save_single_image(src: Path, dest: Path, max_width: int) -> bool:
    """Save single image (optionally downscaled if Pillow is installed). Returns True if resized."""
    resized = False
    saved_tmp: Optional[Path] = None
    try:
        from PIL import Image  # type: ignore

        with Image.open(src) as im:
            w, h = im.size
            need_resize = max_width > 0 and w > max_width
            need_convert = src.suffix.lower() != dest.suffix.lower()
            if need_resize or need_convert:
                out_im = im
                if need_resize:
                    ratio = max_width / float(w)
                    new_h = max(1, int(round(h * ratio)))
                    out_im = im.resize((max_width, new_h), Image.Resampling.LANCZOS)
                    resized = True
                ext_low = dest.suffix.lower()
                if ext_low in (".jpg", ".jpeg"):
                    if out_im.mode not in ("RGB", "L"):
                        out_im = out_im.convert("RGB")
                    fmt = "JPEG"
                    save_kwargs: Dict[str, Any] = {"quality": 90}
                elif ext_low == ".webp":
                    fmt = "WEBP"
                    save_kwargs = {"quality": 90}
                elif ext_low == ".bmp":
                    if out_im.mode not in ("RGB", "L"):
                        out_im = out_im.convert("RGB")
                    fmt = "BMP"
                    save_kwargs = {}
                elif ext_low == ".gif":
                    fmt = "GIF"
                    save_kwargs = {}
                else:
                    fmt = "PNG"
                    save_kwargs = {"optimize": True}
                tmp = dest.with_name(f".{dest.name}.tmp")
                out_im.save(tmp, format=fmt, **save_kwargs)
                saved_tmp = tmp
    except ImportError:
        pass

    if saved_tmp is not None:
        saved_tmp.replace(dest)
        return resized

    try:
        if src.resolve() == dest.resolve():
            return False
    except OSError:
        pass
    tmp = dest.with_name(f".{dest.name}.tmp")
    shutil.copy2(src, tmp)
    tmp.replace(dest)
    return False


def _build_contact_sheet(
    sources: List[Path],
    dest: Path,
    max_width: int = 1920,
    columns: int = 2,
) -> bool:
    """Stitch multiple images into a single labeled contact-sheet PNG. Returns True if Pillow stitched it."""
    from PIL import Image, ImageDraw, ImageFont  # type: ignore

    cols = max(1, min(int(columns), len(sources), 6))
    rows = (len(sources) + cols - 1) // cols
    pad = 16
    header_h = 28
    cell_w = max(240, (max(640, max_width) - pad * (cols + 1)) // cols)

    loaded: List[Tuple[str, Image.Image, Tuple[int, int]]] = []
    for idx, sp in enumerate(sources, start=1):
        with Image.open(sp) as raw:
            orig_size = raw.size
            im = raw.convert("RGB")
            ratio = min(1.0, cell_w / float(max(1, im.width)))
            nw = max(1, int(round(im.width * ratio)))
            nh = max(1, int(round(im.height * ratio)))
            if ratio < 1.0:
                im = im.resize((nw, nh), Image.Resampling.LANCZOS)
            loaded.append((f"[{idx}] {sp.name} ({orig_size[0]}x{orig_size[1]})", im, orig_size))

    row_heights: List[int] = []
    for r in range(rows):
        chunk = loaded[r * cols : (r + 1) * cols]
        max_h = max(item[1].height for item in chunk)
        row_heights.append(max_h + header_h)

    sheet_w = pad + cols * (cell_w + pad)
    sheet_h = pad + sum(rh + pad for rh in row_heights)
    canvas = Image.new("RGB", (sheet_w, sheet_h), color=(18, 22, 30))
    draw = ImageDraw.Draw(canvas)
    try:
        font = ImageFont.load_default()
    except Exception:
        font = None

    y_cur = pad
    for r in range(rows):
        rh = row_heights[r]
        for c in range(cols):
            idx = r * cols + c
            if idx >= len(loaded):
                break
            label, im, _ = loaded[idx]
            x_cur = pad + c * (cell_w + pad)
            draw.rectangle(
                [x_cur, y_cur, x_cur + cell_w, y_cur + rh],
                fill=(28, 34, 46),
                outline=(68, 82, 106),
                width=1,
            )
            draw.text((x_cur + 8, y_cur + 7), label[:72], fill=(226, 232, 240), font=font)
            x_img = x_cur + (cell_w - im.width) // 2
            canvas.paste(im, (x_img, y_cur + header_h))
        y_cur += rh + pad

    tmp = dest.with_name(f".{dest.name}.tmp")
    canvas.save(tmp, format="PNG", optimize=True)
    tmp.replace(dest)
    return True


def stage_images_for_drive_hop(
    cfg: AppConfig,
    *,
    source_path: Optional[str] = None,
    source_paths: Optional[List[str]] = None,
    dest_dir: Optional[str] = None,
    output_name: Optional[str] = None,
    contact_sheet: Optional[bool] = None,
    max_width: int = 1920,
    columns: int = 2,
    cleanup_previous: bool = False,
    queue_workspace: Optional[str] = None,
) -> Dict[str, Any]:
    """Stage one or more local images onto disk inside a Gemini-accessible connected folder for Drive-Hop vision."""
    raw_list: List[str] = []
    if source_paths and isinstance(source_paths, list):
        raw_list.extend(str(p).strip() for p in source_paths if str(p).strip())
    if source_path and str(source_path).strip():
        raw_list.insert(0, str(source_path).strip())

    if not raw_list:
        raise ValueError("Provide 'source_path' or non-empty 'source_paths'.")

    resolved_sources: List[Path] = []
    for raw in raw_list:
        p = Path(raw).expanduser().resolve()
        if not p.is_file():
            raise ValueError(f"Image file not found: {p}")
        if p.suffix.lower() not in SUPPORTED_IMAGE_EXTS:
            raise ValueError(
                f"Unsupported image extension '{p.suffix}' for {p.name}. "
                f"Supported: {', '.join(sorted(SUPPORTED_IMAGE_EXTS))}"
            )
        resolved_sources.append(p)

    staging_dir, matched_root = resolve_staging_dir(dest_dir, queue_workspace, cfg, create=True)
    max_w = max(128, min(int(1920 if max_width is None else max_width), 4096))
    cols = max(1, min(int(2 if columns is None else columns), 6))

    removed_prev = 0
    if cleanup_previous:
        for child in staging_dir.iterdir():
            if child.is_file() and child.suffix.lower() in SUPPORTED_IMAGE_EXTS:
                try:
                    child.unlink()
                    removed_prev += 1
                except OSError:
                    pass

    want_sheet = (len(resolved_sources) > 1) if contact_sheet is None else bool(contact_sheet)
    staged_files: List[Dict[str, Any]] = []
    mode_used = "single"
    pillow_available = True
    try:
        import PIL  # noqa: F401
    except ImportError:
        pillow_available = False

    if want_sheet and len(resolved_sources) >= 1 and pillow_available:
        mode_used = "contact_sheet"
        fname = sanitize_filename(
            output_name or f"contact_sheet_{int(time.time() * 1000)}.png",
            default_ext=".png",
        )
        if not fname.endswith(".png"):
            fname = os.path.splitext(fname)[0] + ".png"
        out_path = staging_dir / fname
        _build_contact_sheet(resolved_sources, out_path, max_width=max_w, columns=cols)
        w, h = _probe_image_size(out_path)
        staged_files.append(
            {
                "staged_path": str(out_path),
                "filename": out_path.name,
                "width": w,
                "height": h,
                "size_bytes": out_path.stat().st_size,
                "sha256": _sha256_file(out_path),
                "source_count": len(resolved_sources),
            }
        )
    else:
        if want_sheet and not pillow_available:
            mode_used = "multi_copy_no_pillow"
        elif len(resolved_sources) > 1:
            mode_used = "multi_copy"
        for idx, sp in enumerate(resolved_sources, start=1):
            if output_name and len(resolved_sources) == 1:
                fname = sanitize_filename(output_name, default_ext=sp.suffix.lower() or ".png")
            elif output_name:
                base_name = sanitize_filename(output_name, default_ext=sp.suffix.lower() or ".png")
                stem, ext = os.path.splitext(base_name)
                fname = f"{stem}_{idx}{ext}"
            else:
                ts_ms = int(time.time() * 1000)
                prefix = f"hop_{ts_ms}_{idx}_" if len(resolved_sources) > 1 else f"hop_{ts_ms}_"
                fname = sanitize_filename(f"{prefix}{sp.name}", default_ext=sp.suffix.lower() or ".png")
            out_path = staging_dir / fname
            resized = _save_single_image(sp, out_path, max_width=max_w)
            w, h = _probe_image_size(out_path)
            staged_files.append(
                {
                    "staged_path": str(out_path),
                    "filename": out_path.name,
                    "source_path": str(sp),
                    "width": w,
                    "height": h,
                    "resized": resized,
                    "size_bytes": out_path.stat().st_size,
                    "sha256": _sha256_file(out_path),
                }
            )

    primary = staged_files[0]
    return {
        "ok": True,
        "mode": mode_used,
        "staging_dir": str(staging_dir),
        "staged_path": primary["staged_path"],
        "filename": primary["filename"],
        "staged_files": staged_files,
        "removed_previous": removed_prev,
        "mounted_folder_match": matched_root is not None,
        "matched_mounted_root": str(matched_root) if matched_root else None,
        "gdrive_cli_installed": bool(shutil.which("gdrive")),
        "drive_hop_next_steps": [
            "1. Load Drive tool if needed: lookup_skills('system:drive-find') and expand client:upload_to_drive.",
            f"2. Call client:upload_to_drive(FilePath='{primary['staged_path']}', FileName='{primary['filename']}') -> record drive_file_id.",
            f"3. Call drive:download_file_content(file_id=<drive_file_id>, local_filename='{primary['filename']}') -> record local_file_path.",
            "4. Call sandbox view_file on local_file_path (waitForPreviousTools=true if chained) to inspect with multimodal vision.",
        ],
    }


def cleanup_staged_images(
    cfg: AppConfig,
    *,
    dest_dir: Optional[str] = None,
    older_than_minutes: int = 0,
    queue_workspace: Optional[str] = None,
) -> Dict[str, Any]:
    """Delete staged vision images safely (restricted strictly to vision staging folders)."""
    staging_dir, _ = resolve_staging_dir(dest_dir, queue_workspace, cfg, create=False)
    # Guardrail: refuse to wipe arbitrary folders unless folder is named 'vision' or inside '.terminal_hub'
    norm_parts = [p.lower() for p in staging_dir.parts]
    if staging_dir.name.lower() != VISION_SUBDIR and ".terminal_hub" not in norm_parts:
        raise ValueError(
            f"Refusing to clean non-staging directory '{staging_dir}'. "
            "Target must be a '.terminal_hub/vision' staging folder."
        )

    mins = max(0, int(0 if older_than_minutes is None else older_than_minutes))
    cutoff = time.time() - mins * 60
    deleted: List[str] = []
    skipped = 0
    if staging_dir.is_dir():
        for child in staging_dir.iterdir():
            if not child.is_file() or child.suffix.lower() not in SUPPORTED_IMAGE_EXTS:
                continue
            try:
                if mins > 0 and child.stat().st_mtime > cutoff:
                    skipped += 1
                    continue
                child.unlink()
                deleted.append(child.name)
            except OSError:
                skipped += 1
    return {
        "ok": True,
        "staging_dir": str(staging_dir),
        "deleted_count": len(deleted),
        "deleted_files": deleted,
        "skipped_count": skipped,
    }
