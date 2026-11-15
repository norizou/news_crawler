#!/usr/bin/env python3
"""ワードクラウドの型（漢字「馬」のシルエット）をフォントから作り直す.

元の字形は Noto Sans JP（SIL Open Font License 1.1）のいちばん太いウェイト。
フォント本体はリポジトリに含めないので、作り直すときだけ取得して渡す:

  https://github.com/google/fonts/tree/main/ofl/notosansjp
  （NotoSansJP[wght].ttf。ライセンスは同じ場所の OFL.txt）

出力は白地(255)に黒(0)の2値 PNG で、白い部分には単語を置かない。画が細いと
単語が入らないので、太いウェイトの字形を使う。

--aspect を付けると、字形をその縦横比まで引き伸ばす。同梱の型は 16:9 の
キャンバスいっぱいに広がるよう、横に引き伸ばしてある。

絵文字のような線画を型にするときは --fill-holes を付ける。線を太らせて隙間を
ふさぎ、外側から塗りつぶして、中まで詰まったシルエットにする。

使い方:
  uv run python scripts/make_wordcloud_mask.py <NotoSansJP.ttf> \
      --aspect 16:9 [--out config/wordcloud_mask_keiba.png] [--char 馬] [--weight 900] \
      [--fill-holes]
"""

import argparse
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageOps

GLYPH_SIZE = 1000  # 描画する字の大きさ（px）
CANVAS = 1400  # 字がはみ出さない大きさの作業用キャンバス
CLOSE = 9  # --fill-holes: 線の隙間をふさぐために太らせる幅（奇数）
FATTEN = 5  # --fill-holes: 仕上げに全体を太らせる幅（奇数）
OUTSIDE = 128  # --fill-holes: 外側の目印に使う値


def fill_holes(glyph: Image.Image) -> Image.Image:
    closed = glyph.filter(ImageFilter.MinFilter(CLOSE))
    ImageDraw.floodfill(closed, (0, 0), OUTSIDE)
    filled = closed.point(lambda v: 255 if v == OUTSIDE else 0)
    filled = filled.filter(ImageFilter.MaxFilter(CLOSE))  # 太らせた分を戻す
    filled = ImageChops.darker(filled, glyph)  # 元の線は残す
    return filled.filter(ImageFilter.MinFilter(FATTEN))


def parse_aspect(value: str) -> float:
    try:
        w, h = (float(x) for x in value.split(":"))
        if w <= 0 or h <= 0:
            raise ValueError
    except ValueError:
        raise argparse.ArgumentTypeError(f"縦横比は 16:9 の形で指定します: {value!r}") from None
    return w / h


def build_mask(
    font_path: Path, char: str, weight: int, holes: bool, aspect: float | None = None
) -> Image.Image:
    font = ImageFont.truetype(str(font_path), GLYPH_SIZE)
    try:
        font.set_variation_by_axes([weight])
    except OSError:
        pass  # 可変フォントでなければそのまま使う

    glyph = Image.new("L", (CANVAS, CANVAS), 255)
    ImageDraw.Draw(glyph).text(
        (CANVAS // 2, CANVAS // 2), char, font=font, fill=0, anchor="mm"
    )
    glyph = glyph.point(lambda v: 0 if v < 128 else 255)
    if holes:
        glyph = fill_holes(glyph)

    bbox = ImageOps.invert(glyph).getbbox()
    if bbox is None:
        raise SystemExit(f"字形が描けませんでした: {char!r}（フォントに無い文字かもしれません）")
    glyph = glyph.crop(bbox)
    if aspect is not None:
        # 高さはそのままに、幅だけを伸縮して指定の縦横比にする
        size = (round(glyph.height * aspect), glyph.height)
        glyph = glyph.resize(size, Image.Resampling.LANCZOS).point(
            lambda v: 0 if v < 128 else 255
        )
    return glyph


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("font", type=Path, help="フォントファイル（Noto Sans JP など）")
    parser.add_argument(
        "--out", type=Path, default=Path("config/wordcloud_mask_keiba.png"), help="出力先 PNG"
    )
    parser.add_argument("--char", default="馬", help="型にする文字（既定: 馬）")
    parser.add_argument("--weight", type=int, default=900, help="可変フォントの太さ（既定: 900）")
    parser.add_argument("--fill-holes", action="store_true", help="線画を中まで塗りつぶす")
    parser.add_argument(
        "--aspect",
        type=parse_aspect,
        default=None,
        help="引き伸ばす縦横比（例: 16:9）。省略で字形のまま",
    )
    args = parser.parse_args()

    mask = build_mask(args.font, args.char, args.weight, args.fill_holes, args.aspect)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    mask.convert("1").save(args.out, optimize=True)
    print(f"{args.out}  {mask.width}x{mask.height}")


if __name__ == "__main__":
    main()
