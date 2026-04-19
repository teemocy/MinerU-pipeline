# MinerU Pipeline

端到端的 PDF 转 Markdown 工具集，基于 [MinerU](https://github.com/opendatalab/MinerU) 实现。支持智能按目录层级分割大型 PDF，调用 MinerU 进行 OCR 转换，自动合并结果并输出带绝对图片路径的 Markdown 文件。

## 工具概览

| 文件 | 说明 |
|------|------|
| `pdf2md.py` | **主工具** — 端到端 PDF 转 Markdown 流水线 |
| `consolidate.py` | 后处理 — 合并多文档输出、重写图片路径、分割大文件 |
| `mineru_pipeline.py` | 基础流水线 — 固定分页 chunk 后调用 MinerU |
| `pdf_chapter_splitter/` | PDF 目录检测与分割模块 |

## 快速开始

### 安装依赖

```bash
pip install pymupdf
```

并安装 [MinerU](https://github.com/opendatalab/MinerU)（需要独立部署 OCR 服务或使用本地后端）。

### 基本用法

```bash
# 使用本地 pipeline 后端（无需额外服务器）
python3 pdf2md.py input.pdf -o output/ -b pipeline

# 使用远程 MinerU VLM 服务器
python3 pdf2md.py input.pdf -o output/ -b vlm-http-client --server-url http://gpu-server:30000

# 自定义分页阈值（默认 500 页）
python3 pdf2md.py input.pdf -o output/ --page-threshold 200

# 保留临时文件用于调试
python3 pdf2md.py input.pdf -o output/ --keep-temps
```

### 全部参数

```
python3 pdf2md.py <input.pdf> -o <output_dir> [options]

参数:
  input_pdf              输入 PDF 文件路径
  -o, --output-dir       输出目录（必填）
  --page-threshold N     分块最大页数（默认: 500）
  -b, --backend          MinerU 后端: pipeline | vlm-http-client | vlm-auto-engine（默认: vlm-http-client）
  --server-url URL       MinerU 服务器地址（默认: http://127.0.0.1:30000）
  --mineru-cmd CMD       MinerU 命令（默认: mineru）
  --keep-temps           保留临时文件
```

## 处理流程

```
PDF → 智能分割 → MinerU OCR → 合并 → 后处理
```

### Step 1: 智能 PDF 分割

对于超过阈值页数的 PDF，按以下优先级分割：

1. **书签层级分割** — 读取 PDF 书签目录树，按一级标题分块；若某块仍超限，按二级标题再分，逐层递归直到无法再分
2. **文本模式检测** — 无书签时，扫描页面文本匹配章节标题模式（如 `Chapter X`、`1. Title`）
3. **固定大小分割** — 以上方法均无法处理时，按阈值页数均分

### Step 2: OCR 转换

每个分块调用 MinerU 进行 PDF 转 Markdown，支持多种后端：

| 后端 | 说明 |
|------|------|
| `pipeline` | 本地运行，无需额外服务器 |
| `vlm-auto-engine` | 本地 GPU 加速，高精度 |
| `vlm-http-client` | 连接远程 VLM 服务器 |

### Step 3: 合并结果

- 所有分块的图片汇总到 `{output}/images/`，以 `c0001_` 前缀避免命名冲突
- 所有分块的 Markdown 合并为单个 `{output}/{name}.md`

### Step 4: 后处理

- 图片路径改为 `file://` 绝对路径，确保本地可打开
- 超过 1MB 的 Markdown 自动按一级标题分块，输出到 `{output}/{name}/` 子目录，同时保留完整文件

## 输出结构

```
output/
├── document.md              # 完整 Markdown（图片路径为 file:// 绝对路径）
├── images/                  # 所有图片（c0001_xxx.jpg 格式）
└── document/                # 仅当 Markdown > 1MB 时生成
    ├── document_full.md     # 完整文档副本
    ├── document_001_Chapter_A_Introduction.md
    ├── document_002_Chapter_B_Transactions.md
    └── ...
```

## 其他工具

### consolidate.py

合并 `merged/` 目录下多个 MinerU 输出文档到 `docs/` 和 `images/`：

```bash
python3 consolidate.py [PROJECT_ROOT]
```

### mineru_pipeline.py

基础版流水线，按固定页数分块后调用 MinerU：

```bash
python3 mineru_pipeline.py input.pdf -o output/ --chunk-size 20
```

### pdf_chapter_splitter

独立的 PDF 目录分割工具：

```bash
# 查看目录结构
python3 pdf_chapter_splitter/pdf_chapter_splitter.py doc.pdf --toc

# 按一级目录分割
python3 pdf_chapter_splitter/pdf_chapter_splitter.py doc.pdf -o output/

# 按两级目录分割
python3 pdf_chapter_splitter/pdf_chapter_splitter.py doc.pdf --depth 2
```
