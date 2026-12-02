"""Audiveris 引擎封装。

调用本地安装的 Audiveris CLI 进行批量识别。
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from pathlib import Path

from .base import OmrEngine, OmrError
from .preprocessing import write_book

_DEFAULT_AUDIVERIS_EXE = r"F:\software\Audiveris\Audiveris.exe"
_CONFIG_PATH = Path(__file__).resolve().parents[2].parent / ".audiveris_config.json"


def _read_config_path() -> str | None:
    """从本地配置文件读取用户设置的 Audiveris.exe 路径。"""
    try:
        if _CONFIG_PATH.exists():
            data = json.loads(_CONFIG_PATH.read_text(encoding="utf-8"))
            value = data.get("audiveris_exe")
            if isinstance(value, str) and value.strip():
                return value.strip()
    except Exception:  # noqa: BLE001
        pass
    return None


def _resolve_audiveris_exe() -> Path:
    """优先级：环境变量 > 用户配置文件 > 默认路径。"""
    env_value = os.environ.get("AUDIVERIS_EXE")
    if env_value and env_value.strip():
        return Path(env_value.strip())
    cfg = _read_config_path()
    if cfg:
        return Path(cfg)
    return Path(_DEFAULT_AUDIVERIS_EXE)


def save_audiveris_config(exe_path: str) -> Path:
    """把用户选择的 Audiveris.exe 路径写入本地配置。"""
    _CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    _CONFIG_PATH.write_text(
        json.dumps({"audiveris_exe": exe_path}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return _CONFIG_PATH


log = logging.getLogger(__name__)
_BOOK_NAME = "recognition"
_CLI_TIMEOUT = 600


class _RecognitionFailure(OmrError):
    """Audiveris ran, but the export may improve with different preprocessing."""


@dataclass(frozen=True)
class _Export:
    xml: bytes
    page_measures: tuple[int, ...]
    page_staffs: tuple[frozenset[tuple[int, str]], ...]
    staff_count: int
    has_meter: bool
    clef_warnings: int
    rhythm_warnings: int

    @property
    def quality(self) -> tuple[bool, int]:
        return self.has_meter, -(2 * self.clef_warnings + self.rhythm_warnings)

    def improves_on(self, first: _Export) -> bool:
        # An apparently cleaner rhythm can come from losing a staff or measures.
        return (
            self.staff_count >= first.staff_count
            and all(new >= old for new, old in zip(self.page_measures, first.page_measures))
            and all(new.issuperset(old) for new, old in zip(self.page_staffs, first.page_staffs))
            and self.quality > first.quality
        )


def _read_score(path: Path) -> bytes:
    if path.suffix != ".mxl":
        return path.read_bytes()

    with zipfile.ZipFile(path) as archive:
        if "META-INF/container.xml" in archive.namelist():
            container = ET.fromstring(archive.read("META-INF/container.xml"))
            for entry in container.iter():
                if entry.tag.rsplit("}", 1)[-1] == "rootfile" and entry.get("full-path"):
                    return archive.read(entry.attrib["full-path"])
        for name in archive.namelist():
            if not name.startswith("META-INF/") and name.endswith((".xml", ".musicxml")):
                return archive.read(name)
    raise _RecognitionFailure("Audiveris 的 MXL 里没有 MusicXML 乐谱")


def _inspect_export(xml: bytes, cli_output: str) -> _Export:
    root = ET.fromstring(xml)
    if root.tag != "score-partwise" or root.find("./part/measure/note/pitch") is None:
        raise _RecognitionFailure("Audiveris 未导出包含音符的五线谱")

    page_measures: tuple[int, ...] = ()
    active_staffs: dict[int, set[tuple[int, str]]] = {}
    staff_count = 0
    for part_index, part in enumerate(root.findall("part")):
        measures = part.findall("measure")
        if not measures:
            continue
        per_page = [0]
        for index, measure in enumerate(measures):
            if index and measure.find("print[@new-page='yes']") is not None:
                per_page.append(0)
            per_page[-1] += 1
            staff_set = active_staffs.setdefault(len(per_page) - 1, set())
            staff_set.update((part_index, note.findtext("staff", "1"))
                             for note in measure.findall("note[pitch]"))
        if (len(per_page), sum(per_page)) > (len(page_measures), sum(page_measures)):
            page_measures = tuple(per_page)
        staff_count += max(
            (int(element.text) for element in part.findall(".//attributes/staves") if element.text),
            default=1,
        )
    return _Export(
        xml, page_measures,
        tuple(frozenset(active_staffs[index]) for index in range(len(page_measures))),
        staff_count, root.find("./part/measure/attributes/time") is not None,
        cli_output.count("no recognized header clef"),
        cli_output.count("no correct rhythm"),
    )


def _check_book_pages(book: Path, expected: int) -> None:
    if not book.is_file():
        return
    with zipfile.ZipFile(book) as archive:
        root = ET.fromstring(archive.read("book.xml"))
    exported = {int(page.attrib["sheet-number"]) for page in root.findall("./score/page")
                if "sheet-number" in page.attrib}
    missing = sorted(set(range(1, expected + 1)) - exported)
    if missing:
        pages = "、".join(map(str, missing))
        raise _RecognitionFailure(f"共 {expected} 页，第 {pages} 页未识别成功")


class AudiverisEngine(OmrEngine):
    name = "audiveris"

    @staticmethod
    def default_exe_path() -> Path:
        """返回当前生效的 Audiveris.exe 路径（环境变量 > 配置文件 > 默认）。"""
        return _resolve_audiveris_exe()

    @staticmethod
    def config_source_label() -> str:
        if os.environ.get("AUDIVERIS_EXE"):
            return "AUDIVERIS_EXE 环境变量"
        if _read_config_path():
            return "用户配置文件 (.audiveris_config.json)"
        return "程序默认路径"

    def __init__(self, exe_path: Path | None = None) -> None:
        self.exe = exe_path or self.default_exe_path()
        if not self.exe.is_file():
            raise OmrError(f"Audiveris not found at {self.exe}")

    def _recognize(
        self, image_paths: list[Path], directory: Path, *,
        alternate: bool, enlarge: bool, deadline: float,
    ) -> _Export:
        directory.mkdir()
        book = directory / f"{_BOOK_NAME}.tiff"
        write_book(image_paths, book, alternate=alternate, enlarge=enlarge)

        # One upload is one piece. Disable automatic movement splits based on
        # indentation, so the engine can share meter and notation across pages.
        cmd = [
            str(self.exe), "-batch", "-export", "-swap",
            "-constant", "org.audiveris.omr.sheet.ProcessingSwitches.indentations=false",
            "-constant", "org.audiveris.omr.sheet.BookManager.useOpus=false",
            "-output", str(directory), "--", str(book),
        ]
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise OmrError(f"Audiveris 处理超时（{_CLI_TIMEOUT} 秒）")
        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True, timeout=remaining,
                encoding="utf-8", errors="replace",
            )
        except subprocess.TimeoutExpired as exc:
            raise OmrError(f"Audiveris 处理超时（{_CLI_TIMEOUT} 秒）") from exc
        except OSError as exc:
            raise OmrError(f"无法启动 Audiveris：{exc}") from exc

        output = f"{result.stdout}\n{result.stderr}"
        expected = len(image_paths)
        try:
            _check_book_pages(book.with_suffix(".omr"), expected)
            export = next((path for suffix in (".mxl", ".xml", ".musicxml")
                           if (path := book.with_suffix(suffix)).is_file()), None)
            if export is None:
                log.warning("Audiveris exit %s: %s", result.returncode, output[-2000:])
                raise _RecognitionFailure(f"Audiveris 未能将 {expected} 页导出为一份完整乐谱")
            recognition = _inspect_export(_read_score(export), output)
        except (ET.ParseError, KeyError, ValueError, OSError, zipfile.BadZipFile) as exc:
            raise _RecognitionFailure(f"Audiveris 导出文件无法读取：{exc}") from exc

        exported_pages = len(recognition.page_measures)
        if exported_pages != expected:
            raise _RecognitionFailure(f"应导出 {expected} 页，MusicXML 实际包含 {exported_pages} 页")
        return recognition

    def transcribe(self, image_paths: list[Path], out_dir: Path) -> Path:
        if not image_paths:
            raise OmrError("没有输入图片")

        out_dir = out_dir.resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        run = Path(tempfile.mkdtemp(prefix="recognition-", dir=out_dir))
        deadline = time.monotonic() + _CLI_TIMEOUT
        selected = "primary"
        failures: list[str] = []
        try:
            best = self._recognize(
                image_paths, run / selected, alternate=False, enlarge=False, deadline=deadline,
            )
        except _RecognitionFailure as exc:
            best = None
            failures.append(str(exc))
            log.info("Audiveris first pass: %s", exc)

        enlarge = best is None or best.clef_warnings >= 2
        attempts = [("enlarged", False), ("retry", True)] if enlarge else [("retry", True)]
        for stage, alternate in attempts:
            if best is not None and best.quality == (True, 0):
                break
            try:
                retry = self._recognize(
                    image_paths, run / stage, alternate=alternate, enlarge=enlarge, deadline=deadline,
                )
                if best is None or retry.improves_on(best):
                    best = retry
                    selected = stage
            except _RecognitionFailure as exc:
                failures.append(str(exc))
                log.info("Audiveris retry: %s", exc)
            except OmrError as exc:
                if best is None:
                    raise
                log.info("Audiveris retry stopped: %s", exc)
                break

        if best is None:
            raise OmrError("识别失败：" + "；".join(dict.fromkeys(failures)))

        target = out_dir / "score.musicxml"
        temporary = run / target.name
        temporary.write_bytes(best.xml)
        temporary.replace(target)
        log.info(
            "Audiveris selected %s: %s pages, %s clef warnings, %s rhythm warnings",
            selected, len(best.page_measures), best.clef_warnings, best.rhythm_warnings,
        )
        return target
