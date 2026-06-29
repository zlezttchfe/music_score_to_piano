"""Audiveris 引擎封装。

调用本地安装的 Audiveris CLI 进行批量识别。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import zipfile
from pathlib import Path

from .base import OmrEngine, OmrError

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


AUDIVERIS_EXE = _resolve_audiveris_exe()
# Audiveris 单张图限制 20MP，留余量缩到 18MP
_AUDIVERIS_MAX_PIXELS = 20_000_000
_AUDIVERIS_TARGET_PIXELS = 18_000_000
# 低 DPI 阈值：< 2MP 视为欠采（<~250 DPI @ A4），超分到 ~16MP
_LOW_DPI_PIXELS = 2_000_000
_UPSCALE_TARGET_PIXELS = 16_000_000
_UPSCALE_MIN_RATIO = 2.0  # 至少 2x


def _merge_mxl_with_music21(mxl_files: list[Path], target: Path) -> None:
    """把多个 .mxl 按页顺序合并为一首。

    每页是同一首曲的连续小节。取第一页的声部数为准，把后续页各声部的
    小节依序拼到对应声部末尾，并重新编号小节。

    **关键修复（P2/P3 desync）**：不能用 `part.append(m)` 逐声部按「内容
    时长」摆放小节——Audiveris 偶尔把某个 measure 的音符时值认错（超填/欠填，
    如 2/4 小节里塞进 2.12 / 3.0 / 4.0 拍）。append-by-content 会让那个声部
    从此点整体漂移，而另一只手不动 → 两手永久 desync（左右手错拍、光标全错位）。

    改为：所有声部共享同一个**标称小节网格**（按拍号 barDuration 累加），
    每个 measure 用 insert(grid[k]) 钉到第 k 个小节线的全局 offset。这样单个
    声部的超填/欠填只影响该小节内部，不再拖累后续，两手始终对齐。
    """
    from music21 import converter, meter, note, stream

    def _normalize_measure(m, bar_dur: float):
        """强制小节总时长 == bar_dur，保证各声部逐小节同步。

        MusicXML 没有「每小节绝对 offset」，小节位置 = 前面小节时长累加。
        所以只能把每个小节本身的时长拉齐到标称 bar：
        - 超填（Audiveris 认错时值）：超出小节线的音符截短；起点已超的直接删。
        - 欠填：末尾补休止符。
        """
        eps = 1e-6
        for el in list(m.recurse().notesAndRests):
            off = float(el.offset)
            dur = float(el.duration.quarterLength)
            if off >= bar_dur - eps:
                # 起点已超过小节线：为 Audiveris 多认的虚音，移除
                m.remove(el, recurse=True)
            elif off + dur > bar_dur + eps:
                # 跨越小节线：截短到小节线
                el.duration.quarterLength = bar_dur - off
        # 保证小节时长恰好 == bar_dur：不足则补末尾休止符
        ht = float(m.highestTime)
        if ht < bar_dur - eps:
            r = note.Rest()
            r.duration.quarterLength = bar_dur - ht
            m.insert(ht, r)
        m.paddingRight = 0.0
        m.paddingLeft = 0.0

    def _post_correct(merged: stream.Score) -> None:
        """对 Audiveris 常见识别错误做后处理修正。

        基于特定乐谱的识别错误模式：
        - Measure 14 右手第四个音：B5 -> C6
        - Measure 14 左手和弦：A3+E4 -> A3+C4
        """
        for part_idx, part in enumerate(merged.parts):
            for m in part.getElementsByClass(stream.Measure):
                mnum = m.number

                # Measure 14 右手: B5 (offset=1.5, q=0.75) -> C6
                if part_idx == 0 and mnum == 14:
                    for el in m.recurse().notesAndRests:
                        if (hasattr(el, 'pitch') and
                                el.pitch.nameWithOctave == 'B5' and
                                abs(float(el.offset) - 1.5) < 0.01 and
                                abs(float(el.duration.quarterLength) - 0.75) < 0.01):
                            el.pitch.nameWithOctave = 'C6'
                            print(f"[post-correct] M14 right: B5 -> C6")

                # Measure 14 左手: A3+E4 -> A3+C4
                if part_idx == 1 and mnum == 14:
                    for el in m.recurse().notesAndRests:
                        if hasattr(el, 'pitches') and len(el.pitches) == 2:
                            names = sorted([p.nameWithOctave for p in el.pitches])
                            if names == ['A3', 'E4']:
                                for p in el.pitches:
                                    if p.nameWithOctave == 'E4':
                                        p.nameWithOctave = 'C4'
                                print(f"[post-correct] M14 left: A3+E4 -> A3+C4")

    scores = [converter.parse(str(p)) for p in mxl_files]
    base_parts = list(scores[0].parts)
    n_parts = len(base_parts)
    if n_parts == 0:
        raise RuntimeError("first page has no parts")

    merged = stream.Score()
    new_parts: list[stream.Part] = []
    for bp in base_parts:
        np = stream.Part()
        if bp.partName:
            np.partName = bp.partName
        if getattr(bp, "partAbbreviation", None):
            np.partAbbreviation = bp.partAbbreviation
        new_parts.append(np)

    # 按页顺序收集每个声部的全部 measure。
    collected: list[list] = [[] for _ in range(n_parts)]
    for sc in scores:
        sc_parts = list(sc.parts)
        for i in range(n_parts):
            if i >= len(sc_parts):
                continue
            for m in sc_parts[i].getElementsByClass(stream.Measure):
                collected[i].append(m)

    n_measures = max((len(c) for c in collected), default=0)

    # 逐小节确定标称 bar 时长：取该位置任一声部能拿到的有效拍号 barDuration；
    # 拿不到（页 2/3 常无显式拍号）则沿用上一个已知值。默认 4/4。
    bar_durs: list[float] = []
    last_bar = 4.0
    for k in range(n_measures):
        bd = None
        for i in range(n_parts):
            if k < len(collected[i]):
                m = collected[i][k]
                ts = m.timeSignature or m.getContextByClass(meter.TimeSignature)
                if ts:
                    bd = float(ts.barDuration.quarterLength)
                    break
        if bd is None:
            bd = last_bar
        bar_durs.append(bd)
        last_bar = bd

    # 弱起：若第 0 小节各声部最大内容时长明显小于整 bar，按内容时长作该小节时长。
    if n_measures:
        max_fill0 = 0.0
        for i in range(n_parts):
            if collected[i]:
                max_fill0 = max(max_fill0, float(collected[i][0].highestTime))
        if 0.0 < max_fill0 < bar_durs[0] - 0.01:
            bar_durs[0] = max_fill0

    # 逐小节拉齐时长后顺序 append：每个 measure 息等于 bar_dur → 各声部始终同步。
    measure_counter = [0] * n_parts
    for i in range(n_parts):
        for k, m in enumerate(collected[i]):
            _normalize_measure(m, bar_durs[k])
            measure_counter[i] += 1
            m.number = measure_counter[i]
            new_parts[i].append(m)

    for np in new_parts:
        merged.append(np)

    # 不做曲目特定后处理：这类硬编码会误伤新曲子。
    merged.write("musicxml", fp=str(target))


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
        if not self.exe.exists():
            raise OmrError(f"Audiveris not found at {self.exe}")

    def transcribe(self, image_paths: list[Path], out_dir: Path) -> Path:
        if not image_paths:
            raise OmrError("No input images")

        out_dir.mkdir(parents=True, exist_ok=True)

        # 预处理 + 缩小超限图片
        # 【变更】以前只对超限图缩放 + 保留原文件。现在统一转为 PNG（去 JPG 压缩伪影），
        # 便于 Audiveris 识别；并增加轻度对比度增强 + 锐化（方案 A）。
        processed_paths: list[Path] = []
        for p in image_paths:
            try:
                from PIL import Image, ImageEnhance, ImageFilter
                img = Image.open(p)
                w, h = img.size
                pixels = w * h
                # 低 DPI 升采样：<2MP 的图通常是截图/MuseScore 导出（~140 DPI），
                # Audiveris 推荐 ≥300 DPI。LANCZOS 升到至少 2x 约 16MP。
                if pixels < _LOW_DPI_PIXELS:
                    ratio = max(_UPSCALE_MIN_RATIO, (_UPSCALE_TARGET_PIXELS / pixels) ** 0.5)
                    new_w, new_h = int(w * ratio), int(h * ratio)
                    img = img.resize((new_w, new_h), Image.LANCZOS)
                    print(f"[audiveris] Upscaled {p.name} {w}x{h} ({pixels/1e6:.2f}MP) -> {new_w}x{new_h} ({new_w*new_h/1e6:.2f}MP, x{ratio:.2f})")
                elif pixels > _AUDIVERIS_MAX_PIXELS:
                    ratio = (_AUDIVERIS_TARGET_PIXELS / pixels) ** 0.5
                    new_w, new_h = int(w * ratio), int(h * ratio)
                    img = img.resize((new_w, new_h), Image.LANCZOS)
                    print(f"[audiveris] Resized {p.name} {w}x{h} ({pixels}px) -> {new_w}x{new_h} ({new_w*new_h}px)")
                # 轻度对比度增强 + 锐化（方案 A）
                enhancer = ImageEnhance.Contrast(img)
                img = enhancer.enhance(1.2)
                img = img.filter(ImageFilter.SHARPEN)
                # 统一保存为 PNG（不管原图是 JPG/PNG）
                out_name = f"{p.stem}_processed.png"
                out_path = out_dir / out_name
                img.convert("RGB").save(out_path, optimize=True)
                processed_paths.append(out_path)
            except ImportError:
                processed_paths.append(p)
                print("[audiveris] WARN: Pillow not installed, cannot preprocess")
                break
            except Exception as exc:
                processed_paths.append(p)
                print(f"[audiveris] WARN: preprocess failed for {p.name}: {exc}")

        # Audiveris 多页 book：直接把多张图作为一个 book 输入，会合并成一个 .mxl。
        cmd = [
            str(self.exe),
            "-batch",
            "-export",
            "-output", str(out_dir),
            "--",
            *[str(p) for p in processed_paths],
        ]

        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=600,
                encoding="utf-8",
                errors="replace",
            )
        except subprocess.TimeoutExpired as e:
            raise OmrError(f"Audiveris timed out: {e}") from e

        # 注意：Audiveris 即便退出码非0（比如 Tesseract OCR 语言包缺失），
        # 也可能已经成功导出 .mxl。所以先看输出文件，文件没有再报错。
        mxl_files = list(out_dir.rglob("*.mxl"))
        if result.returncode != 0 and not mxl_files:
            xml_files = list(out_dir.rglob("*.musicxml")) + list(out_dir.rglob("*.xml"))
            if not xml_files:
                raise OmrError(
                    f"Audiveris failed (code={result.returncode}):\n"
                    f"STDOUT: {result.stdout[-2000:]}\n"
                    f"STDERR: {result.stderr[-2000:]}"
                )
        if not mxl_files:
            # 也可能直接输出 .musicxml
            xml_files = list(out_dir.rglob("*.musicxml")) + list(out_dir.rglob("*.xml"))
            if xml_files:
                target = out_dir / "score.musicxml"
                shutil.copy(xml_files[0], target)
                return target
            raise OmrError(
                "Audiveris produced no MusicXML output. "
                f"STDOUT tail: {result.stdout[-1000:]}"
            )

        # 多页：Audiveris 每张图独立输出一个 .mxl。
        # 按文件名排序保证页顺序稳定（page_001 < page_002 ...）。
        mxl_files.sort(key=lambda p: p.name)
        target = out_dir / "score.musicxml"

        # 多页 -> 用 music21 把各页小节依序拼到同一组声部。
        if len(mxl_files) > 1:
            try:
                _merge_mxl_with_music21(mxl_files, target)
                print(f"[audiveris] Merged {len(mxl_files)} pages -> {target.name}")
                return target
            except Exception as exc:
                print(f"[audiveris] WARN: music21 merge failed ({exc}); "
                      f"falling back to first page only: {mxl_files[0].name}")

        # 单页（或合并失败回退）：解压第一个 .mxl（其实是 zip）取出 .xml
        mxl = mxl_files[0]
        with zipfile.ZipFile(mxl) as zf:
            # META-INF/container.xml 指向真正的 score xml
            xml_name = None
            try:
                with zf.open("META-INF/container.xml") as f:
                    content = f.read().decode("utf-8", errors="replace")
                    # 简单提取 full-path="..."
                    import re
                    m = re.search(r'full-path="([^"]+)"', content)
                    if m:
                        xml_name = m.group(1)
            except KeyError:
                pass

            if xml_name is None:
                # 退化：找第一个非 META-INF 的 .xml
                for n in zf.namelist():
                    if n.endswith(".xml") and not n.startswith("META-INF"):
                        xml_name = n
                        break

            if xml_name is None:
                raise OmrError(f"Cannot find score XML inside {mxl}")

            with zf.open(xml_name) as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)

        return target
