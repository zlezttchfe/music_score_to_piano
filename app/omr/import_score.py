"""Lossless import of digital score files (.mxl, .musicxml, .xml, .mid, .midi).

Parses exact notes & timing directly (100% zero recognition error) and renders
clean sheet-music page PNGs with Verovio + resvg when possible so the player
displays both the visual score and the 88-key piano keyboard.
"""
from __future__ import annotations

from fractions import Fraction
from pathlib import Path

from PIL import Image

from .mxl import Direction, Measure, Note, parse_score, read_musicxml_text
from .playback import build_playback
from .postfix import postfix_score


def import_digital_score(src_path: Path, pages_dir: Path) -> tuple[list[str], dict]:
    """Import a .mxl / .musicxml / .xml / .mid file.

    Returns (page_filenames, result_dict).
    """
    ext = src_path.suffix.lower()
    mxl_text: str | None = None

    if ext in (".mxl", ".musicxml", ".xml"):
        mxl_text = read_musicxml_text(src_path)
        score = parse_score(mxl_text, page=0)
        measures = score.measures
    elif ext in (".mid", ".midi"):
        import music21

        s = music21.converter.parse(str(src_path))
        tmp_xml = pages_dir.parent / "imported.musicxml"
        s.write("musicxml", fp=str(tmp_xml))
        mxl_text = tmp_xml.read_text(encoding="utf-8")
        score = parse_score(mxl_text, page=0)
        measures = score.measures
    else:
        raise ValueError(f"不支持的文件格式: {ext}")

    for i, m in enumerate(measures):
        m.index = i
        m.source = "import"
        m.flags = []

    p_notes = postfix_score(measures)

    # Render clean sheet-music pages with Verovio + resvg (best effort)
    pages_dir.mkdir(parents=True, exist_ok=True)
    page_fnames: list[str] = []
    page_info: list[dict] = []
    if mxl_text:
        try:
            import verovio
            import resvg_py

            tk = verovio.toolkit()
            tk.setOptions({
                "pageWidth": 1400,
                "pageHeight": 1980,
                "scale": 45,
                "adjustPageHeight": True,
                "footer": "none",
                "header": "auto",
            })
            tk.loadData(mxl_text)
            n_pages = tk.getPageCount()
            for p_idx in range(1, min(n_pages, 40) + 1):
                svg = tk.renderToSVG(p_idx)
                png_bytes = resvg_py.svg_to_bytes(svg_string=svg, background="white")
                fname = f"page_{p_idx - 1:03d}.png"
                out_p = pages_dir / fname
                out_p.write_bytes(png_bytes)
                with Image.open(out_p) as im:
                    page_info.append({"width": im.width, "height": im.height, "interline": 12.0})
                page_fnames.append(fname)
        except Exception:
            pass

    if not page_fnames:
        # Fallback placeholder cover image so history cards always render cleanly
        fname = "page_000.png"
        out_p = pages_dir / fname
        im = Image.new("RGB", (900, 320), (248, 249, 252))
        im.save(out_p)
        page_fnames.append(fname)
        page_info.append({"width": 900, "height": 320, "interline": 12.0})

    boxes = [None] * len(measures)
    pb = build_playback(measures, boxes)
    result = {
        "pages": page_info,
        "playback": pb,
        "summary": {
            "measures": len(measures),
            "flagged": [],
            "notes": len(pb["notes"]),
            "seconds": 0.0,
            "postfix": ["无损电子谱直接导入（零误差）"] + p_notes,
            "ai_reviewed": False,
            "import_lossless": True,
        },
    }
    return page_fnames, result
