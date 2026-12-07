"""Safe image & PDF page loader (Module 3).

Uses Pillow for PNG/JPEG (full Unicode path support on Windows) and PyMuPDF (fitz)
for 1-based source PDF page rendering. Raises MediaIOError on any failure.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
from PIL import Image, UnidentifiedImageError

from runtime.exceptions import MediaIOError


def load_material_image(
    abs_path: Path,
    media_type: str,
    page_index: int = 1,
    material_id: str | None = None,
) -> np.ndarray:
    """Load an image or 1-based PDF page as an RGB uint8 numpy array (H, W, 3)."""
    if not isinstance(page_index, int) or isinstance(page_index, bool) or page_index < 1:
        raise MediaIOError(
            f"非法源页码 page_index={page_index!r}（必须为非布尔正整数）",
            error_code="ERR_MEDIA_INVALID_PAGE_INDEX",
            upstream_ref={"material_id": material_id},
        )

    path = Path(abs_path)
    if path.is_symlink() or not path.is_file():
        raise MediaIOError(
            f"媒体文件不存在或为符号链接: {path}",
            error_code="ERR_MEDIA_FILE_MISSING",
            upstream_ref={"material_id": material_id},
        )

    if media_type in ("image/png", "image/jpeg"):
        if page_index != 1:
            raise MediaIOError(
                f"单张图片 {media_type} 的源页码只能为 1，实际为 {page_index}",
                error_code="ERR_MEDIA_PAGE_OUT_OF_RANGE",
                upstream_ref={"material_id": material_id},
            )
        try:
            with Image.open(path) as img:
                rgb = img.convert("RGB")
                arr = np.asarray(rgb, dtype=np.uint8)
            if arr.ndim != 3 or arr.shape[2] != 3 or arr.shape[0] < 2 or arr.shape[1] < 2:
                raise MediaIOError(
                    f"图片尺寸异常: {arr.shape}",
                    error_code="ERR_MEDIA_DECODE_FAILED",
                    upstream_ref={"material_id": material_id},
                )
            return arr
        except MediaIOError:
            raise
        except (UnidentifiedImageError, OSError, ValueError) as exc:
            raise MediaIOError(
                f"图片解码失败 ({path.name}): {exc}",
                error_code="ERR_MEDIA_DECODE_FAILED",
                upstream_ref={"material_id": material_id},
            ) from exc

    if media_type == "application/pdf":
        try:
            import fitz  # PyMuPDF
        except ImportError as exc:
            raise MediaIOError(
                "缺少 PDF 渲染依赖 pymupdf (fitz)",
                error_code="ERR_MEDIA_PDF_ENGINE_MISSING",
                upstream_ref={"material_id": material_id},
            ) from exc
        try:
            doc = fitz.open(str(path))
            try:
                if page_index > len(doc):
                    raise MediaIOError(
                        f"PDF 页码越界: 请求第 {page_index} 页，总页数 {len(doc)}",
                        error_code="ERR_MEDIA_PAGE_OUT_OF_RANGE",
                        upstream_ref={"material_id": material_id},
                    )
                page = doc[page_index - 1]
                pix = page.get_pixmap(matrix=fitz.Matrix(2.0, 2.0), alpha=False)
                arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, 3).copy()
                return arr
            finally:
                doc.close()
        except MediaIOError:
            raise
        except Exception as exc:
            raise MediaIOError(
                f"PDF 第 {page_index} 页渲染失败: {exc}",
                error_code="ERR_MEDIA_PDF_RENDER_FAILED",
                upstream_ref={"material_id": material_id},
            ) from exc

    raise MediaIOError(
        f"不支持的媒体类型: {media_type!r}",
        error_code="ERR_MEDIA_UNSUPPORTED_TYPE",
        upstream_ref={"material_id": material_id},
    )
