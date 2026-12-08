# 🎹 乐谱识别与钢琴伴学软件 v2.0（music_score_to_piano）

> [!IMPORTANT]
> **全新重构版本说明**：本项目现已升级为 **v2.0 全新项目**——在原有单引擎识谱程序的基础上，**彻底重写了前后端架构、重新设计了交互界面，并大幅升级了识别精度与钢琴伴学功能**。
> 原有旧版代码已完整备份归档至 [`legacy` 分支](https://github.com/zlezttchfe/music_score_to_piano/tree/legacy)（以及历史版本 [`v0.1.0`](https://github.com/zlezttchfe/music_score_to_piano/tree/v0.1.0)），随时可查阅回退。

一款面向钢琴初学者的**本地离线高精度五线谱识别与钢琴演奏软件**。上传一张或多张钢琴五线谱图片，软件会通过**双引擎交叉识谱 + 离线视觉精校 + 可选 AI 视觉裁判复查**将其精准还原为真实三角钢琴演奏，并在原谱上实时跟随移动光标、点亮 88 键钢琴键盘。

---

## 🖼️ 界面预览

### 1. 伴学播放页（原谱同步光标 + 单小节定向 AI 复查 + 88 键实时亮灯钢琴键盘）
![伴学播放页](docs/screenshots/player.png)

### 2. 我的琴谱库（历史记录搜索、改名、删除与一键重播）
![我的琴谱库](docs/screenshots/history.png)

### 3. 双引擎与 AI 视觉复查设置（支持多协议与自定义中转站）
![AI 视觉复查设置](docs/screenshots/ai_settings.png)

---

## 🆕 相比旧版（`legacy` / `v0.1.0`）的全面升级

| 维度 | 旧版（`legacy`） | 新版（v2.0 全新项目） |
|---|---|---|
| **识别引擎** | 仅 Audiveris 单引擎 | **双引擎异构交叉投票**：Audiveris（3 尺度几何规则）+ **homr 0.7（UNet + TrOMR 深度学习）**，逐小节分左右手交叉校验 |
| **速度与八度** | 默认 100 BPM 需手动调；漏认 `8va`/`8vb` | **RapidOCR 自动精准读谱首速度（`♩=XX`）**；**OpenCV 虚线追踪 `8va`/`8vb` 起止点**并防跨页泄露 |
| **AI 专家复查** | 无 | 内置 **「⚙️ AI 设置」**（兼容 DeepSeek V4 / Gemini / Claude / OpenAI / 中转站），支持**整曲防幻觉 A/B 裁判复查**与**点击选中任意单小节定向 AI 精查** |
| **界面与交互** | 传统单栏界面、侧边栏历史 | **全新三视图现代界面**（琴谱库卡片搜索/改名/删除、拖放排序上传页、沉浸式伴学播放页） |
| **播放与练琴** | 调速需从头生效、无键盘提示 | **实时 `0.4x–1.5x` 变速不变调**、**原图红线光标逐音同步自动翻页**、**88 键亮灯钢琴键盘（左右手分色）**、**仅左手/仅右手分声部练习**、点击任意小节即点即播 |
| **电子谱导入** | 仅支持图片 | 新增 **`.mxl` / `.musicxml` / `.xml` / `.mid` 无损直导**（Verovio 自动排版，100% 零误差） |
| **可疑处提示** | 静默输出误差 | 双引擎存在分歧或拍子异常的小节在谱面**标黄提醒**，支持一键跳转试听或送交 AI 复查 |

---

## ✨ 核心特性

### 1. 四层高精度识别流水线
- **图像预处理**：自动估算五线谱线距、抑制浅色角标水印、多分辨率超分，适配常见网络琴谱截图与电子版导出图。
- **双引擎异构交叉识别（完全离线免费）**：
  - **引擎 A — Audiveris（几何规则 OMR）**：提取精确小节框坐标、踏板（`Ped.`）、强弱力度（`p / mp / f / ff`）、反复记号与跳房子。
  - **引擎 B — homr（UNet + TrOMR 深度学习模型）**：抗指法数字干扰能力强，擅长密集和弦、全音符与跨行大谱表。
  - **逐小节·左右手独立投票**：两套引擎在每小节的左手、右手分别交叉校验；完全一致直接高置信通过，有分歧则按拍子完整度与连音规则择优，并标黄提醒。
- **离线视觉元信息精校**：
  - **RapidOCR 专项读速度**：精准识别谱首 `♩ = 数字`（BPM），避免传统 OMR 把速度误读或漏读。
  - **OpenCV 虚线追踪 `8va` / `8vb`**：自动识别高八度/低八度虚线起止位置并按行间中线防串行、防跨页泄露。
  - **跨页拍号继承**：自动将首页拍号延续至后续页。
- **可选 AI 视觉「防幻觉裁判模式」**：
  - 网页右上角内置 **「⚙️ AI 设置」**，支持 **OpenAI 兼容格式**（DeepSeek V4、通义千问 VL、智谱 GLM-4V、OpenRouter、OpenAI 及中转站）、**Google Gemini 原生**、**Anthropic Claude 原生**。
  - **防幻觉裁判机制**：只裁剪双引擎存在分歧或拍子异常的疑难小节（左侧自动拼接谱号与调号），把两套专业引擎的候选音符作为选项 A / B 交给视觉大模型对照原图裁决，避免大模型凭空编造错音；所有改动均需通过拍子与音域安全阀才采纳。
  - 支持对历史曲目一键点击 **「✨ AI 复查此曲」**，也支持在谱面上**点击选中任意单个小节**后单独对该小节做高清 AI 精查（可附带听感提示），无需重跑整首。

### 2. 面向初学者的真实钢琴伴学体验
- **真实三角钢琴采样**：内置本地离线 **Salamander Grand Piano** 采样 + Tone.js 演奏引擎，支持延音踏板、强弱力度与反复记号展开。
- **原谱光标实时跟随**：红色光标在上传的原始琴谱上逐音移动并自动翻页滚动，点击谱面任意小节即可选中并跳转起播。
- **88 键交互式钢琴键盘**：实时亮键提示（右手绿色、左手蓝色、标注中央 `C4`），支持点击单个琴键试音。
- **练琴控制**：`0.4x – 1.5x` 实时变速不变调、双手 / 仅右手 / 仅左手分声部试听、空格键播放/暂停。

### 3. 历史记录与无损电子谱导入
- 本地 SQLite 持久化保存所有识别过的曲目与原图，支持**搜索、改名、删除、重新识别**。
- 支持直接导入 `.mxl` / `.musicxml` / `.xml` / `.mid` 电子乐谱源码（Verovio 自动排版谱面，**100% 零误差**演奏）。

---

## 🏗️ 识别架构

```mermaid
flowchart TD
    IMG["上传琴谱图片（单页 / 多页）"] --> PRE["预处理：水印抑制 + 线距估算 + 多尺度超分"]
    PRE --> E1["本地引擎 A：Audiveris（音符、小节框、踏板/力度/反复）"]
    PRE --> E2["本地引擎 B：homr 0.7（UNet + TrOMR 深度学习大谱表）"]
    E1 --> VOTE["双引擎逐小节·分左右手交叉投票 + 拍子修复"]
    E2 --> VOTE
    VOTE --> VIS["离线精校：RapidOCR 速度 + OpenCV 8va/8vb 虚线追踪"]
    VIS -->|"可选：开启 AI 复查"| AI["视觉大模型：全局元信息核对 + 分歧小节 A/B 裁判 + 安全阀"]
    VIS -->|"纯离线模式"| PB["生成钢琴演奏时间轴 + 原图光标 + 88 键钢琴键盘"]
    AI --> PB
```

---

## 📦 使用前需要下载哪些东西？

除了本仓库代码本身，首次在 Windows 上部署还需要准备以下组件（**安装完成后即可完全离线运行**，无需独立显卡）：

| # | 需要下载/安装的内容 | 是否必须 | 大小 | 说明 |
|---|---|---|---|---|
| 1 | **Python 3.11 或 3.12** | 必须 | ~25 MB | 推荐 3.12（不支持 3.10 及以下） |
| 2 | **Audiveris 5.11+（Windows 安装包）** | 必须 | ~85 MB | 主识别引擎，已内置 Java 运行环境，无需另装 Java |
| 3 | **Python 依赖包（`requirements.txt`）** | 必须 | ~300 MB | 包含 FastAPI、`homr[cpu]`、`RapidOCR`、`music21`、`verovio` 等，命令一键安装 |
| 4 | **`homr` 与 `RapidOCR` 深度学习模型权重** | 必须（自动下载） | ~180 MB | 执行初始化命令或首次识谱时**自动下载**（约 150 MB + 30 MB），之后永久离线 |
| 5 | **钢琴采样与播放库（Salamander + Tone.js）** | 已内置 | ~2.3 MB | **已随本仓库打包**在 `app/static/vendor/`，无需单独下载 |
| 6 | **视觉大模型 API Key** | 可选 | — | 不填也能免费纯离线双引擎运行；填了可开启 AI 复查进一步提纯 |

---

## 🛠️ 详细安装步骤（Windows）

### 第 1 步：安装 Python 3.12
1. 前往 [Python 官网](https://www.python.org/downloads/windows/) 下载 **Python 3.12.x (Windows installer 64-bit)**（3.11 也可以）。
2. 双击安装，**务必勾选底部的 `Add python.exe to PATH`**，然后点 `Install Now`。
3. 打开终端（PowerShell 或 CMD），输入 `python --version`，能看到 `Python 3.12.x` 即成功。

### 第 2 步：下载本项目代码
使用 Git 克隆（或直接在 GitHub 页面点右上角绿色 `Code` → `Download ZIP` 解压）：
```powershell
git clone https://github.com/zlezttchfe/music_score_to_piano.git
cd music_score_to_piano
```

### 第 3 步：创建虚拟环境并安装 Python 依赖
在项目根目录下打开 PowerShell，依次运行：
```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements.txt
```
> **国内网络加速提示**：如果下载较慢，可改用清华镜像源：
> ```powershell
> .\.venv\Scripts\python -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
> ```

### 第 4 步：下载并安装 Audiveris（主识别引擎）
1. 前往 [Audiveris Releases 页面](https://github.com/Audiveris/audiveris/releases)，在最新版本的 Assets 中下载：
   - **`Audiveris-5.11.0-windowsConsole-x86_64.msi`**（或更高版本的 `windowsConsole-x86_64.msi` / `windows-x86_64.msi`）
2. **安装方式（二选一即可）**：
   - **方式 A（最简单，推荐）**：直接双击下载的 `.msi` 文件，一路下一步默认安装到 `C:\Program Files\Audiveris\`，本软件会自动检测到它，无需任何额外配置。
   - **方式 B（便携免安装，放在项目目录内）**：把下载的 `.msi` 放到项目根目录，在 PowerShell 中执行（注意需使用绝对路径）：
     ```powershell
     $msi = (Resolve-Path "Audiveris-5.11.0-windowsConsole-x86_64.msi").Path
     Start-Process msiexec -ArgumentList "/a `"$msi`" /qn TARGETDIR=`"$PWD\tools\audiveris`"" -Wait
     ```
     解压后确认存在 `tools\audiveris\Audiveris\Audiveris.exe` 即可。
   - *（如果装在了自定义盘符，也可设置系统环境变量 `AUDIVERIS_PATH` 指向你的 `Audiveris.exe`）*

### 第 5 步：提前下载本地 AI 识谱模型权重（推荐）
为了避免第一次上传琴谱时等待下载模型，建议先在项目根目录执行一次初始化命令（共约 180 MB，下完之后永久离线）：
```powershell
.\.venv\Scripts\homr --init
```
> **提示**：模型权重托管在 GitHub Releases，如果国内网络下载慢或超时，请先开启代理再执行此步；若跳过此步，软件在首次识别图片时也会自动尝试下载。

### 第 6 步：启动使用
直接双击项目根目录下的 **`启动.bat`**（或在终端运行 `.\.venv\Scripts\python run.py`），浏览器会自动打开 `http://127.0.0.1:8765`。关闭弹出的黑色终端窗口即可退出软件。

---

## ⚙️ 可选：配置在线 AI 视觉复查

1. 启动后点击页面右上角 **「⚙️ AI 设置」**。
2. 在「快捷服务商预设」中选择你的模型服务（内置 DeepSeek V4、Google Gemini、OpenAI、Anthropic Claude、OpenRouter、通义千问 VL、智谱 GLM-4V 及自定义 OpenAI 兼容中转站），填入 `API Key` 和**支持看图的多模态视觉模型**（如 `deepseek-flash`、`deepseek-v4-pro`、`gemini-2.5-pro`、`gpt-4o`、`qwen-vl-max`）。
3. 点击 **「🔌 测试连接与看图能力」**，确认返回绿色成功提示后点击「保存设置」。
4. 之后既可以在上传新琴谱时自动复查，也可以在任意已识别曲目的播放页点击 **「✨ AI 复查此曲」**，或**点击谱面选中任意一个小节**后点 **「🔍 AI 复查此小节」** 单独定向精校。
5. **隐私安全**：API Key **仅保存在本机 `data/settings.json`**（已加入 `.gitignore`），不会上传到任何第三方服务器。

---

## 📁 项目结构

```text
.
├── run.py                      # 启动入口（自动挑选空闲端口并打开浏览器）
├── 启动.bat                     # Windows 一键双击启动脚本
├── requirements.txt            # Python 依赖清单
├── app/
│   ├── server.py               # FastAPI 后端接口（上传、识别任务、历史、AI 设置与复查）
│   ├── db.py                   # SQLite 历史记录存储
│   ├── settings.py             # 本地 AI 配置与服务商预设管理
│   ├── omr/
│   │   ├── preprocess.py       # 线距估算、轻水印清理、多尺度缩放
│   │   ├── audiveris.py        # Audiveris CLI 封装与自动路径查找
│   │   ├── homr_engine.py      # homr 深度学习引擎逐页批处理封装
│   │   ├── mxl.py              # MusicXML 解析与状态序列化
│   │   ├── layout.py           # 从 .omr 读取原始像素级小节坐标
│   │   ├── repair.py           # 拍子校验、假连音清理、漏符尾与附点修复
│   │   ├── ensemble.py         # 双引擎对齐（Needleman-Wunsch）与分声部交叉投票
│   │   ├── visual_meta.py      # RapidOCR 速度提取 + OpenCV 8va/8vb 虚线追踪
│   │   ├── ai_review.py        # 多协议视觉大模型客户端与防幻觉 A/B 裁判引擎
│   │   ├── playback.py         # 反复展开、八度移位、踏板/力度/连音线与光标轨道生成
│   │   ├── import_score.py     # .mxl / .musicxml / .mid 无损导入与 Verovio 渲染
│   │   └── pipeline.py         # 四层端到端识别与单曲/单小节 AI 复查流水线
│   └── static/
│       ├── index.html          # 前端单页应用（历史记录 / 上传导入 / 伴学播放 / AI 设置）
│       ├── style.css           # 界面与 88 键钢琴键盘样式
│       ├── app.js              # Tone.js 钢琴播放引擎、光标同步与前端交互
│       └── vendor/             # 本地离线 Tone.js 与 Salamander Grand Piano 采样
└── data/                       # 运行时生成（不纳入 Git）：history.db、settings.json、用户曲目
```

---

## ❓ 常见问题（FAQ）

- **Q：识别一页琴谱大概需要多久？**
  A：纯 CPU 运行双引擎（Audiveris 三尺度 + homr 深度模型），一页通常需要 **30 秒 – 1 分钟**，只需识别一次，之后保存在历史记录里随时秒开播放。
- **Q：支持手机拍的纸质琴谱吗？**
  A：本软件主要针对**清晰的电子版图片或网页截图**优化。手机拍照如果存在倾斜、透视变形或阴影，建议先用扫描软件（如扫描全能王）拉平、去阴影后再上传。
- **Q：提示找不到 `Audiveris.exe` 怎么办？**
  A：确认已按第 4 步安装到 `C:\Program Files\Audiveris\Audiveris.exe` 或 `tools\audiveris\Audiveris\Audiveris.exe`；若装在其他位置，设置环境变量 `AUDIVERIS_PATH` 指向 `Audiveris.exe` 后重启 `启动.bat`。
- **Q：开启「AI 复查」后提示报错或测试连接失败？**
  A：请确认所填模型**支持看图（多模态视觉能力）**，纯文本模型（如 DeepSeek-V3/R1）无法看图；可在「⚙️ AI 设置」中先点「测试连接与看图能力」排查。

---

## 🙏 致谢

本项目基于以下开源项目与音频资源构建：
- [Audiveris](https://github.com/Audiveris/audiveris) — 开源光学乐谱识别引擎
- [homr](https://github.com/liebharc/homr) — 基于 UNet + Transformer 的深度学习 OMR 引擎
- [RapidOCR](https://github.com/RapidAI/RapidOCR) — 高效离线 OCR
- [Tone.js](https://tonejs.github.io/) & Salamander Grand Piano — Web 音频与真实三角钢琴采样
- [Verovio](https://www.verovio.org/) & [music21](https://github.com/cuthbertLab/music21) — 乐谱渲染与数字乐谱解析
