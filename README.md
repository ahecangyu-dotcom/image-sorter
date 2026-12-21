# ImageSorter

> **English Summary**  
> **ImageSorter** is a 100% offline, privacy-first local web application (Python + Pillow, zero AI, zero cloud, zero telemetry) for organizing messy photo folders. For a new project, point it at a source folder (strictly read-only), and it extracts capture timestamps, detects existing category folders and exact SHA-256 duplicates, copies photos into a clean chronological workspace, and gives you a fast browser UI to classify, rename, edit (rotate/flip/crop with a 4× corner loupe), deduplicate, and export CSV reports. Merge Folders moves selected images into the open workspace and sends redundant copies to local trash. You can undo the entire merge in one step. Licensed under MIT.

**ImageSorter** 是一个本地离线图片时间线整理与人工逐张分类工具：选择装满杂乱图片的源文件夹（只读不改原件）→ 自动识别拍摄时间、检测已有分类文件夹与完全重复图片 → 按拍摄时间升序复制到新工作区 → 自定义分类文件夹 → 逐张看图点选分类，直至完成。

---

## 界面预览（合成示例数据）

### 工作区逐张分类
![工作区逐张分类](docs/screenshot-workspace.png)

### 图片编辑器与裁剪放大镜（4× 边角对齐）
![图片编辑器与裁剪放大镜](docs/screenshot-editor.png)

---

## 核心功能

- **新建项目**只读取源文件夹，将图片复制到新工作区。
- **合并文件夹**会移动图片到当前工作区，可逐组选择保留的副本，完成后可一步撤销。
- **两阶段导入向导**：选择源文件夹和输出工作区 → 扫描 → **扫描结果确认** → 复制 → 完成摘要；确认前不创建或写入工作区。
- **已有分类文件夹导入**：自动检测源文件夹第一层已有的合法分类目录，支持默认保留原归类或仅建空分类。
- **完全重复图片提醒与清理**：按 SHA-256 检测完全重复图片，扫描确认页默认推荐「只保留一份」；若选择全部导入，首页/画廊/报告持续提醒并支持一键软删除清理与撤销。
- **逐张分类工作区**：等宽分类按钮、一键「新建分类并移入」、键盘 `←`/`→` 切图、改名（保留时间前缀）、软删除进回收站、LIFO 撤销栈（最多 50 步）。
- **图片基础编辑**：支持 JPEG / PNG / WebP 的 ±90° 旋转、水平镜像、垂直翻转、自由裁剪与 **4× 裁剪放大镜**，编辑前自动备份旧图与缩略图，支持撤销。
- **分页画廊与整理报告**：每页 60 张分页加载（不一次性注入全量数据），支持分类筛选、关键词搜索、时间升/降序、详情弹窗改分类与 CSV 报告导出。
- **最近项目与持久化**：基于 SQLite（`.imagesorter/library.sqlite3`）存储，关闭重开随时继续。

---

## 环境要求与安装

- **Python** ≥ 3.11
- **依赖**：`Pillow >= 10`（其余全部使用 Python 标准库）
- **可选 HEIC 支持**：优先使用 `pillow-heif >= 0.18`。未安装时自动查找 PATH 中支持 HEIC 的 FFmpeg，也可用 `IMAGESORTER_FFMPEG` 优先指定可执行文件路径。

```bash
# 克隆仓库后，推荐使用虚拟环境安装
pip install -e .

# 如需优先用 Pillow 读取 HEIC（可选）
pip install -e ".[heif]"
```

---

## 启动方式

- **下载 Release 包快速启动（Windows 推荐）**：
  1. 从 GitHub Releases 下载最新 `ImageSorter-v0.1.0.zip` 并解压到任意目录；
  2. 在解压目录安装依赖（需 Python ≥ 3.11）：`pip install -e .`（或 `pip install Pillow`）；
  3. 直接双击根目录的 `启动ImageSorter.cmd`（优先使用同目录 `.venv`/`venv`，否则自动查找 PATH 中的 `python` / `py -3`），或运行 `scripts\run.bat`；支持透传命令行参数。
- **已安装包后直接启动**：
  ```bash
  image-sorter
  # 或
  python -m imagesorter
  ```
- **源码直接启动（需当前 Python 已安装 Pillow）**：
  - Windows：双击根目录 `启动ImageSorter.cmd` 或运行 `scripts\run.bat`
  - macOS / Linux：运行 `./scripts/run.sh`
- **常用参数**：
  ```bash
  python -m imagesorter --port 8765 --workspace /path/to/workspace --no-browser
  ```

服务仅监听本机 `127.0.0.1`，端口被占用时自动顺延。默认会打开浏览器。`--no-browser` 只跳过这一步，首次打开页面前服务会一直等待。

### 关闭页面与停止服务

关闭连接到同一服务的**最后一个 ImageSorter 页面**后，服务默认约 **5 秒**后退出。在 Windows 上双击 `scripts\run.bat` 启动时，启动窗口会随之关闭。从已打开的终端手动启动时，服务退出后会返回命令提示符，终端本身保持打开。

- 还有其他标签页或窗口打开时，关闭其中一个不会停止服务。切换站内视图不影响连接，刷新后在 5 秒内重新连接会取消退出。
- 如果正在扫描、复制或执行合并，服务会等当前任务结束且宽限期已过再退出。扫描完成后若仍在等待确认，服务可以退出。此时尚未创建工作区，下次需重新扫描。
- 如果浏览器崩溃或未发出关页通知，服务会在约 180 秒没收到页面心跳后判定连接失效，再等待约 5 秒。浏览器长时间冻结后台标签时也可能触发此行为。

调试、自动化或希望稍后重新打开页面时，可用 `python -m imagesorter --no-auto-close` 保持服务运行。源码启动脚本也接受该参数，例如 `scripts\run.bat --no-auto-close`。需要手动停止时，在启动终端按 `Ctrl+C`。

---

## 使用流程

### 选择文件夹

点击向导中的「选择文件夹…」或首页的「打开已有工作区…」，会在运行服务的电脑上弹出系统文件夹选择窗口。选中后，向导会自动填入绝对路径，首页则直接打开所选工作区。取消不会改变原有内容。同一时间只能打开一个选择窗口。

选好源文件夹后，如果输出路径为空，向导会自动生成默认路径。你也可以选择已有的空文件夹，或在输入框中手动填写尚未创建的新路径。源目录和输出目录不能重叠。

如果缺少 `tkinter`、没有可用的桌面环境，或系统窗口打开失败、选择超时，页面会提示原因并自动切换到页面内目录浏览器。

### 导入与整理

1. **新建整理项目**：在首页点击「＋ 新建整理项目」→ 选择只读源文件夹 → 确认输出工作区（自动生成默认目录）→ 配置导入选项 → 点击「开始扫描」。
2. **扫描结果确认**：查看时间来源分布、不支持/错误文件；勾选需要导入的源第一层已有分类文件夹；针对完全重复图片选择「只保留一份（推荐）」或「全部导入，稍后处理」→ 点击「开始复制」。
3. **逐张分类**：在工作区按拍摄时间升序逐张看图，点击分类按钮移入对应文件夹，或使用「＋ 新建分类并移入…」随时扩展分类；可随时改名、编辑、删除或撤销。
4. **浏览与报告**：在「全部画廊」中分页筛选/搜索/改分类；在「整理报告」中清理多余重复图片并导出 UTF-8 CSV 报告。

---

## 合并文件夹

**合并会移动来源图片。** 如果希望完整保留原文件夹，请使用「新建整理项目」复制图片。合并前先打开接收图片的工作区，再点顶栏「合并文件夹…」选择来源。系统窗口不可用时可用页面内目录浏览器。

### 支持的来源

| 来源 | 识别条件 | 合并后的变化 |
| --- | --- | --- |
| 旧版整理结果 | 根目录含 `_索引/manifest.jsonl` | 清单原样保留，成为历史快照。已移动的文件不再位于清单记录的路径。 |
| 另一个 ImageSorter 工作区 | 含 `.imagesorter/project.json` 和 `.imagesorter/library.sqlite3`，已完成导入 | 同步更新来源数据库，移走的图片退出来源画廊，来源分类记录保留。 |
| 普通图片文件夹 | 非工作区且不含 `_索引/manifest.jsonl` 的普通目录 | 默认忽略隐藏项与常见缓存目录，递归扫描可见图片并全部移入目标「待分类」；不支持格式跳过不移动；不创建 `.imagesorter`。 |

现在直接支持以上三种来源（旧版整理结果、ImageSorter 工作区、普通图片文件夹）。两个目录不能相同或互相包含。合并期间请勿在其他程序或实例中移动、编辑两边的文件。跨盘移动需要目标盘有足够空间，程序会先校验复制结果。

### 扫描、选择与确认

1. 扫描期间不移动图片。可取消选择、扫描或预览。工作区只扫描有效图片；旧版目录和普通图片文件夹递归扫描，默认忽略隐藏项（如 `.trashed-*`）、常见缓存目录、`_` 开头内部目录和链接。支持的格式与导入一致，GIF 可并入，HEIC 可用 pillow-heif 或 FFmpeg 解码。缺失、损坏和不支持的文件会列入跳过清单并保留在原处。
2. 展开「分类映射与非重复图片」和跳过清单，核对来源与目标。程序重新计算文件实际字节的 SHA-256，同时检查两个目录内部以及跨目录的完全重复。仅外观相似的图片不会被合并为一组。
3. 每组保留一份。默认优先保留当前工作区编号最小的副本，否则保留来源中拍摄时间最早的一份，未知时间排后，同一时间按相对路径选择。可翻页逐组改选或点「全部采用推荐」重置所有页。
4. 点击「开始合并」，核对新增数、双方回收数和新分类，再点「确认合并」。执行中不能取消，关闭最后一页后服务会等合并结束再退出。操作完成后可从摘要进入画廊。

选中的当前副本留在原处。选中的来源副本和非重复来源图片移入当前工作区。其余副本分别进入所在工作区的 `.imagesorter/trash/` 或旧版/普通来源的 `_删除回收站/`，不会永久删除。文件名冲突时追加哈希或数字后缀，避免覆盖。

旧版清单按输出相对路径匹配，继承拍摄时间、时间来源、可信度、原文件名、自定义名和主分类。没有匹配记录时按文件实际信息和顶层目录识别，时间无效时沿用导入的时间识别规则。另一个工作区的图片继承其数据库元数据。普通图片文件夹中的可见图片按导入的时间识别规则提取时间，全部进入目标「待分类」（不按子目录建分类）。同名分类忽略大小写复用，保留的图片需要新分类时自动创建。空分类、旧版「其他_待确认」「其他/待确认」及非法分类映射到「待分类」。原有编号不变，新编号递增，画廊默认按拍摄时间升序混排，未知时间排在最后。

### 可选清理与撤销

- 默认保留来源空目录。如需清理，在完成摘要中点「清理旧文件区空文件夹（N 个）」，核对来源路径、数量和按相对路径排序的完整目录列表后再确认。列表较长时可滚动查看，点「取消」或按 Esc 可退出。程序自底向上移除普通空目录，包括因子目录移除而变空的父目录。来源根目录、内部目录、隐藏和缓存目录、链接及含文件的目录均受保护。不会删除任何文件，也不会清理目标工作区。
- 清理不另占撤销步骤。在完成摘要点「撤销本次合并」，或在目标工作区点「撤销上一步」。如有后续操作，须按逆序先撤销它们，撤销栈最多保留 50 步。撤销合并会恢复双方文件和记录，重建清理掉的目录，并移除本次新建且已空的分类。
- 请保留两边的目录、内部数据和回收站。若原路径被占用、图片已变更或来源工作区版本变化，撤销可能被拒绝，以免覆盖文件。执行失败会尝试回滚。异常中断后请重新打开**目标工作区**触发恢复。如果恢复受阻，请先恢复来源路径、文件和访问权限，再重新打开，不要自行删除 `.imagesorter/merge_pending.json`。

---

## 工作区目录结构

```text
<workspace>/
├─ 待分类/                    # 未分类图片
├─ <自定义分类>/               # 用户新建或导入的分类文件夹
└─ .imagesorter/              # 内部数据目录（不出现在画廊与分类中）
   ├─ project.json            # 项目元数据与状态
   ├─ library.sqlite3         # 唯一权威索引
   ├─ thumbs/                 # 缩略图缓存（最长边 360px）
   ├─ previews/               # 预览缓存（最长边 1600px）
   ├─ trash/                  # 软删除回收站（支持撤销恢复）
   ├─ edit_backup/            # 编辑前原图与缩略图备份
   ├─ import_report.json      # 导入阶段统计报告
   └─ logs/                   # 运行日志
```

---

## 时间识别规则（按优先级回退）

1. EXIF `DateTimeOriginal`（high）
2. EXIF `DateTimeDigitized`（high）
3. EXIF `DateTime`（medium）
4. 文件名日期/时间戳模式（medium，支持 `IMG_YYYYMMDD_HHMMSS`、`Screenshot_YYYY-MM-DD-HH-MM-SS`、`QQ截图`、`CamScanner`、13 位毫秒时间戳、纯日期等）
5. 文件系统时间（low，取创建时间与修改时间较早值）
6. 无有效时间（none，归档前缀为 `9999-99-99_00-00-00__时间未知__`，排序在最后）

---

## 支持格式与限制

- **支持导入与查看**：JPEG（`.jpg`/`.jpeg`）、PNG、WebP、GIF；HEIC/HEIF 可选用 `pillow-heif` 或 FFmpeg。
- FFmpeg 只在内存中解码首帧。即使扩展名误写成 JPG 或 PNG，也会按 HEIC 文件头识别。缩略图、预览和全尺寸查看均返回 JPEG，原文件保持不变。若无法读取 EXIF 时间，会回退到文件名或文件系统时间。缺少解码器或解码失败时，导入报告和合并预览会列出跳过原因。
- **支持像素编辑**：JPEG、PNG、WebP；GIF 与 HEIC 禁止编辑（按钮自动禁用，服务端拒绝）。
- **明确不做**：不接任何 AI/云模型，不做自动分类或自动打标签；不联网、不上传图片、无遥测；不提供远程/多用户访问。

---

## 隐私与安全

- 仅监听本机回环 `127.0.0.1`，校验 `Host` / `Origin` / `Sec-Fetch-Site` 与路径越界。
- 所有前端资源完全本地化，无任何外部 CDN、字体或图标请求。
- 最近项目记录保存在本机用户配置目录（Windows `%APPDATA%\ImageSorter\recent.json`，macOS/Linux `~/.config/imagesorter/recent.json`）。

---

## 开发与测试

```bash
# 生成纯合成示例图片（不含任何真实照片）
python scripts/make_demo_data.py ./demo_data/sample_photos

# 运行全部单元测试（无需提前 pip install）
python -m unittest discover -s tests -v
```

### 项目结构

```text
image-sorter/
├─ pyproject.toml
├─ README.md
├─ LICENSE
├─ CHANGELOG.md
├─ 启动ImageSorter.cmd        # Windows 便携双击启动器
├─ .github/workflows/test.yml
├─ docs/                      # 合成数据示例截图
├─ scripts/                   # run.bat, run.sh, make_demo_data.py
├─ src/imagesorter/
│  ├─ cli.py / __main__.py    # 命令行入口
│  ├─ fs.py                   # 路径安全、目录浏览、最近项目
│  ├─ folder_dialog.py        # 系统文件夹选择窗口与子进程管理
│  ├─ media.py                # 探测、缩略图/预览、像素编辑（Pillow 延迟导入）
│  ├─ scanner.py              # 时间识别、两阶段扫描与复制导入
│  ├─ store.py                # SQLite 工作区、分类、操作与撤销栈
│  ├─ merge.py                # 来源识别、跨目录去重与推荐
│  ├─ merge_transaction.py    # 合并、恢复、撤销与空目录清理
│  ├─ server.py               # 本地 HTTP 服务与 REST API
│  └─ web/                    # 纯静态前端（index.html, style.css, app.js）
└─ tests/                     # unittest 自动化测试（纯合成图片）
```

---

## 许可证

本项目基于 [MIT License](LICENSE) 开源。
