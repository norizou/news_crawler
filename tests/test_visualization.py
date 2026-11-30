"""Tests for visualization module."""

import re
from collections import Counter

import numpy as np
from PIL import Image, ImageDraw

from news_crawler.visualization import VisualizationGenerator


def _ellipse_mask(path, size=(400, 300)):
    """White image with a black ellipse, like the bundled silhouette."""
    img = Image.new("L", size, 255)
    ImageDraw.Draw(img).ellipse((20, 20, size[0] - 20, size[1] - 20), fill=0)
    img.save(path)
    return path


KEIBA_FREQ = Counter({"競馬": 10, "武豊": 8, "秋華賞": 6, "エリザベス女王杯": 5, "調教": 4})


def test_visualization_generator_detection():
    # Detect font without crashing
    viz = VisualizationGenerator()
    # It might be None in some CI environments, but shouldn't crash
    assert hasattr(viz, 'font_path')

def test_generate_wordcloud(tmp_path):
    viz = VisualizationGenerator()
    freq = Counter({
        "AI": 10,
        "Python": 8,
        "Sudachi": 6,
        "Scraper": 5,
        "NLP": 4
    })

    output_path = tmp_path / "wordcloud.png"
    success = viz.generate_wordcloud(freq, output_path)

    assert success
    assert output_path.exists()
    assert output_path.stat().st_size > 0


def test_generate_wordcloud_svg(tmp_path):
    viz = VisualizationGenerator()
    freq = Counter({
        "競馬": 10,
        "武豊": 8,
        "秋華賞": 6,
    })

    output_path = tmp_path / "wordcloud.svg"
    success = viz.generate_wordcloud(freq, output_path, width=800, height=400)

    assert success
    assert output_path.exists()
    content = output_path.read_text(encoding="utf-8")
    assert '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 800 400"' in content
    assert 'style="max-width: 100%; height: auto;"' in content

def test_empty_frequencies(tmp_path):
    viz = VisualizationGenerator()
    freq = Counter()

    output_path = tmp_path / "empty.png"
    assert not viz.generate_wordcloud(freq, output_path)
    assert not output_path.exists()


def test_load_mask_centres_shape_on_canvas(tmp_path):
    mask_path = _ellipse_mask(tmp_path / "mask.png", size=(300, 300))

    mask = VisualizationGenerator.load_mask(mask_path, 800, 400)

    assert mask is not None
    assert mask.shape == (400, 800)
    assert set(np.unique(mask)) == {0, 255}
    cols = np.where((mask == 0).any(axis=0))[0]
    # A square shape on a wide canvas leaves equal white bands left and right.
    assert abs(cols[0] - (799 - cols[-1])) <= 3
    assert cols[0] > 150


def test_load_mask_treats_transparency_as_outside(tmp_path):
    img = Image.new("RGBA", (200, 200), (0, 0, 0, 0))
    ImageDraw.Draw(img).ellipse((20, 20, 180, 180), fill=(0, 0, 0, 255))
    path = tmp_path / "alpha.png"
    img.save(path)

    mask = VisualizationGenerator.load_mask(path, 400, 400)

    assert mask is not None
    assert mask[0, 0] == 255
    assert mask[200, 200] == 0


def test_masked_layout_stays_inside_shape_and_repeats_words(tmp_path):
    viz = VisualizationGenerator()
    mask = VisualizationGenerator.load_mask(_ellipse_mask(tmp_path / "mask.png"), 800, 640)
    assert mask is not None

    clouds = viz.layout_in_mask(KEIBA_FREQ, mask)

    placed = [item for wc in clouds for item in wc.layout_]
    # Few distinct words still fill the shape: words repeat across passes.
    assert len(placed) > len(KEIBA_FREQ) * 3
    rows = np.where((mask == 0).any(axis=1))[0]
    cols = np.where((mask == 0).any(axis=0))[0]
    for (_word, _freq), _size, (y, x), _orientation, _color in placed:
        assert rows[0] <= y <= rows[-1]
        assert cols[0] <= x <= cols[-1]
    # The largest size is fixed by the canvas, not by how long the top words are.
    assert max(item[1] for item in placed) == 44


def test_generate_wordcloud_svg_with_mask(tmp_path):
    viz = VisualizationGenerator()
    mask_path = _ellipse_mask(tmp_path / "mask.png")

    output_path = tmp_path / "masked.svg"
    assert viz.generate_wordcloud(
        KEIBA_FREQ, output_path, width=800, height=640, mask_path=mask_path
    )

    content = output_path.read_text(encoding="utf-8")
    assert content.count("<svg") == 1
    assert content.count("</svg>") == 1
    assert '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 800 640"' in content
    assert 'style="max-width: 100%; height: auto;"' in content
    # The pale silhouette sits behind the words.
    image_at = content.index('<image width="800" height="640" href="data:image/png;base64,')
    assert image_at < content.index("<text")
    assert len(re.findall(r"<text ", content)) > len(KEIBA_FREQ) * 3


def test_generate_wordcloud_png_with_mask(tmp_path):
    viz = VisualizationGenerator()
    mask_path = _ellipse_mask(tmp_path / "mask.png")

    output_path = tmp_path / "masked.png"
    assert viz.generate_wordcloud(
        KEIBA_FREQ, output_path, width=800, height=640, mask_path=mask_path
    )

    with Image.open(output_path) as img:
        assert img.size == (800, 640)
        assert img.convert("RGB").getpixel((0, 0)) == (255, 255, 255)


def test_missing_mask_falls_back_to_rectangle(tmp_path, capsys):
    viz = VisualizationGenerator()

    output_path = tmp_path / "fallback.svg"
    assert viz.generate_wordcloud(
        KEIBA_FREQ, output_path, width=800, height=400, mask_path=tmp_path / "nope.png"
    )

    content = output_path.read_text(encoding="utf-8")
    assert 'viewBox="0 0 800 400"' in content
    assert "<image" not in content
    assert "mask not found" in capsys.readouterr().out


def test_empty_mask_path_is_plain_rectangle(tmp_path):
    viz = VisualizationGenerator()

    plain = tmp_path / "plain.svg"
    blank = tmp_path / "blank.svg"
    assert viz.generate_wordcloud(KEIBA_FREQ, plain, width=800, height=400)
    assert viz.generate_wordcloud(KEIBA_FREQ, blank, width=800, height=400, mask_path="")

    assert plain.read_text(encoding="utf-8") == blank.read_text(encoding="utf-8")
