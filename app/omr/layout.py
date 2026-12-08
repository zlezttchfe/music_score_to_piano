"""Read page geometry (systems, staves, measures) from an Audiveris .omr project.

Used to place the playback cursor on the user's original image.
All coordinates returned are in the pixel space of the image given to
Audiveris; callers divide by the preprocessing scale.
"""
from __future__ import annotations

import zipfile
from dataclasses import dataclass, field
from pathlib import Path
import xml.etree.ElementTree as ET


@dataclass
class MeasureBox:
    system: int
    left: float
    right: float
    top: float
    bottom: float
    staff_tops: list[float] = field(default_factory=list)
    staff_bottoms: list[float] = field(default_factory=list)


def read_layout(omr_path: Path) -> list[MeasureBox]:
    boxes: list[MeasureBox] = []
    with zipfile.ZipFile(omr_path) as z:
        sheets = sorted(n for n in z.namelist()
                        if n.startswith("sheet#") and n.endswith(".xml") and n.count("/") == 1)
        for sn in sheets:
            root = ET.fromstring(z.read(sn))
            for page in root.findall("page"):
                for si, system in enumerate(page.findall("system")):
                    tops, bottoms = [], []
                    for staff in system.iter("staff"):
                        lines = staff.findall("lines/line")
                        if not lines:
                            continue
                        ys = [float(p.get("y")) for ln in lines for p in ln.findall("point")]
                        tops.append(min(ys))
                        bottoms.append(max(ys))
                    if not tops:
                        continue
                    for st in system.findall("stack"):
                        boxes.append(MeasureBox(
                            system=si,
                            left=float(st.get("left")), right=float(st.get("right")),
                            top=min(tops), bottom=max(bottoms),
                            staff_tops=tops, staff_bottoms=bottoms))
    return boxes


def boxes_to_dict(boxes: list[MeasureBox | None]) -> list[dict | None]:
    out = []
    for b in boxes:
        if b is None:
            out.append(None)
        else:
            out.append({
                "system": b.system, "left": b.left, "right": b.right,
                "top": b.top, "bottom": b.bottom,
                "staff_tops": b.staff_tops, "staff_bottoms": b.staff_bottoms,
            })
    return out


def boxes_from_dict(items: list[dict | None]) -> list[MeasureBox | None]:
    out = []
    for d in items:
        if d is None:
            out.append(None)
        else:
            out.append(MeasureBox(
                system=d["system"], left=d["left"], right=d["right"],
                top=d["top"], bottom=d["bottom"],
                staff_tops=d.get("staff_tops", []),
                staff_bottoms=d.get("staff_bottoms", []),
            ))
    return out
