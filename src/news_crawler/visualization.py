"""Visualization module for generating word clouds."""

import base64
import io
from collections import Counter
from pathlib import Path
from typing import Any

import matplotlib
import numpy as np
from matplotlib import colormaps, font_manager
from PIL import Image
from wordcloud import WordCloud

# Use Agg backend to avoid GUI issues in headless environment
matplotlib.use("Agg")

# Font name fragments (lowercase) that indicate CJK/Japanese glyph coverage,
# used to search fonts matplotlib already knows about when none of the
# hardcoded candidate paths below exist on this machine.
_JAPANESE_FONT_NAME_KEYWORDS = (
    "hiragino",
    "noto sans jp",
    "noto sans cjk",
    "yu gothic",
    "yu mincho",
    "meiryo",
    "ms gothic",
    "ms mincho",
    "ud gothic",
    "biz ud",
)

# --- 型（マスク）つきワードクラウドの詰め方 -----------------------------------
# 大きさは高さ 640px のキャンバスを基準にした値で、実際の高さに比例して伸縮する。
_MASK_BASE_HEIGHT = 640
_MASK_PADDING = 12  # キャンバスの端と型のあいだの余白
# (最大文字サイズ, 最小文字サイズ) を1回ぶんとして、上から順に流し込む。
# 1回目で頻度順に大きい単語を置き、2回目以降は残った隙間を短い単語で埋める。
# wordcloud は1回の中では文字を小さくする一方で、長い単語が1つ入らないだけで
# 以降が全部小さくなる。大きさを固定した回を重ねるほうが隙間がよく埋まる。
_MASK_PASSES = ((44, 18), (16, 16), (13, 13), (11, 11), (9, 9), (7, 7), (6, 6))
_MASK_MAIN_WORDS = 150  # 1回目に置く単語数の上限
_MASK_FILL_WORDS = 3000  # 隙間埋めの回の上限（実際は隙間が尽きたところで止まる）
_MASK_FILL_MAX_CHARS = 4  # 隙間埋めに使う単語の長さの上限
_MASK_BACKDROP_RGB = (226, 232, 240)  # 単語の後ろに敷くシルエットの色
_MASK_COLOR_RANGE = (0.0, 0.78)  # viridis のうち使う範囲（明るい黄色は地の色に埋もれる）
_MASK_BOLD_WEIGHT = 600  # 太字フォントで並べたときに SVG へ書く font-weight
_INK_THRESHOLD = 250  # これより暗い画素は単語が置かれた場所とみなす


def _mask_color(
    word: str,
    font_size: int,
    position: tuple[int, int],
    orientation: int | None,
    random_state: Any = None,
    **kwargs: object,
) -> str:
    lo, hi = _MASK_COLOR_RANGE
    r, g, b, _ = colormaps["viridis"](random_state.uniform(lo, hi))
    return f"rgb({int(r * 255)}, {int(g * 255)}, {int(b * 255)})"


class VisualizationGenerator:
    """Generator for word clouds from word frequencies."""

    def __init__(self, font_path: str | None = None) -> None:
        self.font_path = font_path or self._detect_japanese_font()
        # Seed for deterministic layouts
        self.random_state = 42

    def _detect_japanese_font(self) -> str | None:
        """Attempt to detect a Japanese font on the system.

        Checks common install paths first (fast, no font-cache scan needed),
        then falls back to searching matplotlib's already-loaded font list by
        name, since Japanese fonts are frequently installed at user- or
        distro-specific paths (e.g. macOS's Hiragino/Noto Sans JP) that can't
        all be enumerated as fixed paths.
        """
        candidates = [
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/truetype/fonts-japanese-gothic.ttf",
            "/usr/share/fonts/truetype/takao-gothic/TakaoGothic.ttf",
            "/usr/share/fonts/truetype/ipafont-gothic/ipag.ttf",
            "/usr/share/fonts/truetype/noto/NotoSansJP-Regular.otf",
            "/usr/share/fonts/opentype/noto/NotoSansJP-Regular.otf",
            "/System/Library/Fonts/ヒラギノ角ゴシック W3.ttc",  # macOS
            "/System/Library/Fonts/ヒラギノ角ゴシック W6.ttc",  # macOS
            "/System/Library/Fonts/PingFang.ttc",  # macOS (older versions)
            "C:\\Windows\\Fonts\\msjh.ttc",      # Windows
            "C:\\Windows\\Fonts\\msgothic.ttc",  # Windows
        ]
        for path in candidates:
            if Path(path).exists():
                return path

        for font in font_manager.fontManager.ttflist:
            name = font.name.lower()
            if any(kw in name for kw in _JAPANESE_FONT_NAME_KEYWORDS) and Path(
                font.fname
            ).exists():
                return font.fname

        return None

    def _mask_font(self) -> tuple[str | None, bool]:
        """Font used inside a mask: the bold sibling of the detected font when there is one.

        Thin strokes are hard to read on the tinted silhouette. Returns (path, is_bold).
        """
        if self.font_path and self.font_path.endswith(" W3.ttc"):
            bold = self.font_path.removesuffix(" W3.ttc") + " W6.ttc"
            if Path(bold).exists():
                return bold, True
        return self.font_path, False

    @staticmethod
    def load_mask(mask_path: str | Path | None, width: int, height: int) -> np.ndarray | None:
        """Read a silhouette image and centre it on a width x height canvas.

        Returns a uint8 array where 0 is the shape (words go here) and 255 is
        outside, or None when no usable mask is given.
        """
        if not mask_path:
            return None
        path = Path(mask_path)
        if not path.exists():
            print(f"Warning: wordcloud mask not found, using a plain rectangle: {path}")
            return None
        try:
            with Image.open(path) as raw:
                rgba = raw.convert("RGBA")
        except OSError as e:
            print(f"Warning: cannot read wordcloud mask {path}, using a plain rectangle: {e}")
            return None

        # Transparent pixels count as outside.
        flat = Image.new("RGBA", rgba.size, "white")
        flat.alpha_composite(rgba)
        shape = flat.convert("L")

        pad = round(_MASK_PADDING * height / _MASK_BASE_HEIGHT)
        scale = min((width - 2 * pad) / shape.width, (height - 2 * pad) / shape.height)
        if scale <= 0:
            print(f"Warning: canvas {width}x{height} is too small for the wordcloud mask")
            return None
        size = (max(1, round(shape.width * scale)), max(1, round(shape.height * scale)))
        shape = shape.resize(size, Image.Resampling.LANCZOS).point(
            lambda v: 0 if v < 128 else 255
        )
        canvas = Image.new("L", (width, height), 255)
        canvas.paste(shape, ((width - size[0]) // 2, (height - size[1]) // 2))
        mask = np.array(canvas, dtype=np.uint8)
        if not (mask == 0).any():
            print(f"Warning: wordcloud mask has no dark area, using a plain rectangle: {path}")
            return None
        return mask

    def layout_in_mask(
        self, frequencies: Counter[str], mask: np.ndarray, background_color: str = "white"
    ) -> list[WordCloud]:
        """Pack words into the mask shape; returns one laid-out WordCloud per pass."""
        font_path, _ = self._mask_font()
        scale = mask.shape[0] / _MASK_BASE_HEIGHT
        short = {w: f for w, f in frequencies.items() if len(w) <= _MASK_FILL_MAX_CHARS}
        free = mask.copy()
        clouds: list[WordCloud] = []
        for i, (max_size, min_size) in enumerate(_MASK_PASSES):
            words = frequencies if i == 0 else short
            if not words or not (free == 0).any():
                break
            wc = WordCloud(
                font_path=font_path,
                mask=free,
                background_color=background_color,
                random_state=self.random_state + i,
                max_words=_MASK_MAIN_WORDS if i == 0 else _MASK_FILL_WORDS,
                max_font_size=max(1, round(max_size * scale)),
                min_font_size=max(1, round(min_size * scale)),
                repeat=True,
                relative_scaling=0.05 if i == 0 else 0,
                margin=1,
                prefer_horizontal=0.8,
                color_func=_mask_color,
            )
            try:
                wc.generate_from_frequencies(dict(words))
            except ValueError:
                # No room left at this size; smaller passes may still fit.
                continue
            if not wc.layout_:
                continue
            clouds.append(wc)
            ink = np.array(wc.to_image().convert("L")) < _INK_THRESHOLD
            free = np.where(ink, 255, free).astype(np.uint8)
        return clouds

    @staticmethod
    def _backdrop(mask: np.ndarray, background_color: str) -> Image.Image:
        """The silhouette in a pale tint on the background colour."""
        size = (mask.shape[1], mask.shape[0])
        return Image.composite(
            Image.new("RGB", size, background_color),
            Image.new("RGB", size, _MASK_BACKDROP_RGB),
            Image.fromarray(mask),
        )

    def _write_masked(
        self,
        clouds: list[WordCloud],
        mask: np.ndarray,
        output_path: Path,
        background_color: str,
    ) -> None:
        height, width = mask.shape
        backdrop = self._backdrop(mask, background_color)

        if output_path.suffix.lower() != ".svg":
            out = np.array(backdrop)
            for wc in clouds:
                layer = np.array(wc.to_image().convert("RGB"))
                ink = np.array(wc.to_image().convert("L")) < _INK_THRESHOLD
                out[ink] = layer[ink]
            Image.fromarray(out).save(str(output_path))
            return

        svgs = [wc.to_svg(embed_font=False) for wc in clouds]
        lines = svgs[0].splitlines()
        closing = lines.index("</svg>")
        extra = [ln for svg in svgs[1:] for ln in svg.splitlines() if ln.startswith("<text")]
        lines[closing:closing] = extra

        buf = io.BytesIO()
        backdrop.quantize(colors=16).save(buf, format="PNG", optimize=True)
        image_tag = (
            f'<image width="{width}" height="{height}" '
            f'href="data:image/png;base64,{base64.b64encode(buf.getvalue()).decode("ascii")}"/>'
        )
        first_text = next(i for i, ln in enumerate(lines) if ln.startswith("<text"))
        lines.insert(first_text, image_tag)

        content = "\n".join(lines)
        if self._mask_font()[1]:
            content = content.replace(
                "font-weight:normal;", f"font-weight:{_MASK_BOLD_WEIGHT};", 1
            )
        output_path.write_text(self._responsive_svg(content, width, height), encoding="utf-8")

    @staticmethod
    def _responsive_svg(svg_content: str, width: int, height: int) -> str:
        """Swap the fixed width/height for a viewBox so Obsidian and browsers scale it."""
        old_tag = f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}">'
        new_tag = (
            f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
            'style="max-width: 100%; height: auto;">'
        )
        if old_tag not in svg_content:
            print(
                f"Warning: wordcloud SVG header is not {width}x{height}; "
                "it was left as is and will not scale with the note width"
            )
            return svg_content
        return svg_content.replace(old_tag, new_tag, 1)

    def generate_wordcloud(
        self,
        frequencies: Counter[str],
        output_path: Path,
        width: int = 800,
        height: int = 400,
        background_color: str = "white",
        mask_path: str | Path | None = None,
    ) -> bool:
        """Generate a word cloud image and save it to output_path.

        With mask_path, words are packed into that silhouette (centred on the
        width x height canvas) over a pale copy of it. Without it, or when the
        file cannot be used, the cloud is the plain rectangle.
        """
        if not frequencies:
            return False

        try:
            mask = self.load_mask(mask_path, width, height)
            if mask is not None:
                clouds = self.layout_in_mask(frequencies, mask, background_color)
                if clouds:
                    output_path.parent.mkdir(parents=True, exist_ok=True)
                    self._write_masked(clouds, mask, output_path, background_color)
                    return True
                print("Warning: no word fits the wordcloud mask, using a plain rectangle")

            wc = WordCloud(
                font_path=self.font_path,
                width=width,
                height=height,
                background_color=background_color,
                random_state=self.random_state,
                max_words=100
            )
            wc.generate_from_frequencies(frequencies)

            output_path.parent.mkdir(parents=True, exist_ok=True)
            if output_path.suffix.lower() == ".svg":
                svg_content = self._responsive_svg(
                    wc.to_svg(embed_font=False), width, height
                )
                output_path.write_text(svg_content, encoding="utf-8")
            else:
                wc.to_file(str(output_path))
            return True
        except Exception as e:
            print(f"Error generating wordcloud: {e}")
            return False
