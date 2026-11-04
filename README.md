# PDF OCR

Converts PDFs to Markdown that keeps the source formatting — headings, **bold**,
_italics_, bulleted and numbered lists, figure captions — using the PDF's text
layer, with Tesseract OCR for scanned pages. Page numbers, running headers and
footers are stripped, and sentences split across pages are rejoined.

A plain-text mode (`--format txt`) OCRs every page instead.

## Setup

```sh
brew install tesseract            # plus tesseract-lang for non-English languages
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

## Usage

Each PDF taken from `input/` is moved to `processed/` once its output is written,
so dropping new files into `input/` and rerunning only converts the new ones.

Subject-specific handling: Symbol-font math characters (≠ ≤ × π …) are restored,
chemical formulas get subscripts (H₂SO₄), equation boxes become one line per equation,
and tables are kept as Markdown tables.

### LaTeX equations (maths / physics)

Square-root signs and fraction bars are drawn as vector graphics in these PDFs, so the
text layer can't reproduce them. Maths and physics files (NCERT codes such as `jemh101`,
`keph101`) are therefore converted with [Marker](https://github.com/datalab-to/marker),
which OCRs each page and writes equations as LaTeX (`$\sqrt{2}$`, `$\frac{a}{b}$`).
It's free and runs offline, but is slow (~20–25 s/page on an M1). Override per run with
`--latex` (any file) or `--no-latex` (fast pipeline only).

Marker needs llama.cpp: `brew install llama.cpp`. Models (a few GB) download on first use.

```sh
.venv/bin/python ocr.py                        # every PDF in input/ -> output/<name>.md
.venv/bin/python ocr.py some.pdf -o results/
.venv/bin/python ocr.py --format txt           # plain OCR text -> output/<name>.txt
.venv/bin/python ocr.py --format txt --dpi 400 --lang eng+hin
```
