# ImageSorter

> **Local offline photo timeline organizer and manual sorter.**  
> ImageSorter is a privacy-first, 100% offline local web application (Python + Pillow, zero AI, zero cloud) that scans a source folder read-only, detects capture timestamps, sorts and copies photos into a clean workspace, and lets you classify, rename, edit, and deduplicate them one by one.

本地离线图片时间线整理与人工逐张分类工具：选择装满杂乱图片的源文件夹（只读不改原件）→ 自动识别拍摄时间、检测已有分类与完全重复图片 → 按时间升序复制到新工作区 → 自定义分类文件夹并逐张看图分类，直至完成。

- **100% 本地离线**：仅监听 `127.0.0.1`，无 AI、无联网、无遥测。
- **源目录只读**：始终复制到新工作区，绝不移动、改名或删除源文件。
- **许可证**：MIT License（详见 [LICENSE](LICENSE)）。

（完整使用说明、截图与发布文档将在阶段 2 补全。）
