# ImageSorter

> **English Summary**  
> **ImageSorter** is a 100% offline, privacy-first local web application (Python + Pillow, zero AI, zero cloud, zero telemetry) for organizing messy photo folders. Point it at any source folder (strictly read-only), and it extracts capture timestamps, detects existing category folders and exact SHA-256 duplicates, copies photos into a clean chronological workspace, and gives you a fast browser UI to classify, rename, edit (rotate/flip/crop with a 4× corner loupe), deduplicate, and export CSV reports. Licensed under MIT.

**ImageSorter** 是一个本地离线图片时间线整理与人工逐张分类工具：选择装满杂乱图片的源文件夹（只读不改原件）→ 自动识别拍摄时间、检测已有分类文件夹与完全重复图片 → 按拍摄时间升序复制到新工作区 → 自定义分类文件夹 → 逐张看图点选分类，直至完成。

---

## 界面预览（合成示例数据）

### 工作区逐张分类
![工作区逐张分类](docs/screenshot-workspace.png)

### 图片编辑器与裁剪放大镜（4× 边角对齐）
![图片编辑器与裁剪放大镜](docs/screenshot-editor.png)

---

## 核心功能

- **源目录只读**：始终复制到新工作区，绝不移动、改名或删除源文件。
- **两阶段导入向导**：设置（服务端目录选择器）→ 扫描 → **扫描结果确认** → 复制 → 完成摘要；确认前不创建或写入工作区。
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
- **可选 HEIC 支持**：`pillow-heif >= 0.18`（未安装时导入阶段会跳过 HEIC 并在报告中明确列出，不会静默丢图）

```bash
# 克隆仓库后，推荐使用虚拟环境安装
pip install -e .

# 如需支持 HEIC 读取（可选）
pip install -e ".[heif]"
```

---

## 启动方式

- **已安装包后直接启动**：
  ```bash
  image-sorter
  # 或
  python -m imagesorter
  ```
- **源码直接启动（需当前 Python 已安装 Pillow）**：
  - Windows：双击或运行 `scripts\run.bat`
  - macOS / Linux：运行 `./scripts/run.sh`
- **常用参数**：
  ```bash
  python -m imagesorter --port 8765 --workspace /path/to/workspace --no-browser
  ```
  服务仅绑定 `127.0.0.1`（端口占用时自动顺延），启动后默认自动打开浏览器；在终端按 `Ctrl+C` 停止。

---

## 使用流程

1. **新建整理项目**：在首页点击「＋ 新建整理项目」→ 选择只读源文件夹 → 确认输出工作区（自动生成默认目录）→ 配置导入选项 → 点击「开始扫描」。
2. **扫描结果确认**：查看时间来源分布、不支持/错误文件；勾选需要导入的源第一层已有分类文件夹；针对完全重复图片选择「只保留一份（推荐）」或「全部导入，稍后处理」→ 点击「开始复制」。
3. **逐张分类**：在工作区按拍摄时间升序逐张看图，点击分类按钮移入对应文件夹，或使用「＋ 新建分类并移入…」随时扩展分类；可随时改名、编辑、删除或撤销。
4. **浏览与报告**：在「全部画廊」中分页筛选/搜索/改分类；在「整理报告」中清理多余重复图片并导出 UTF-8 CSV 报告。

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

- **支持导入与查看**：JPEG（`.jpg`/`.jpeg`）、PNG、WebP、GIF；HEIC 为可选（需安装 `pillow-heif`）。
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
├─ .github/workflows/test.yml
├─ docs/                      # 合成数据示例截图
├─ scripts/                   # run.bat, run.sh, make_demo_data.py
├─ src/imagesorter/
│  ├─ cli.py / __main__.py    # 命令行入口
│  ├─ fs.py                   # 路径安全、目录浏览、最近项目
│  ├─ media.py                # 探测、缩略图/预览、像素编辑（Pillow 延迟导入）
│  ├─ scanner.py              # 时间识别、两阶段扫描与复制导入
│  ├─ store.py                # SQLite 工作区、分类、操作与撤销栈
│  ├─ server.py               # 本地 HTTP 服务与 REST API
│  └─ web/                    # 纯静态前端（index.html, style.css, app.js）
└─ tests/                     # unittest 自动化测试（纯合成图片）
```

---

## 许可证

本项目基于 [MIT License](LICENSE) 开源。
