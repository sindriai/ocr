"""Convert PDFs to Markdown (keeping headings, bold, italics and lists) or plain OCR text."""

import argparse
import io
import re
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

import pymupdf
import pymupdf4llm
import pytesseract
from PIL import Image

# Pages with fewer embedded characters than this are treated as scanned.
MIN_TEXT_CHARS = 20

PROJECT_DIR = Path(__file__).resolve().parent
INPUT_DIR = PROJECT_DIR / "input"
OUTPUT_DIR = PROJECT_DIR / "output"
PROCESSED_DIR = PROJECT_DIR / "processed"

# Legacy "Symbol" font glyphs land in the Private Use Area as U+F000 + Symbol code.
SYMBOL_FONT = {
    0x2B: "+", 0x2D: "−", 0x3D: "=", 0x3C: "<", 0x3E: ">", 0x70: "π", 0x61: "α",
    0x62: "β", 0x67: "γ", 0x64: "δ", 0x44: "Δ", 0x71: "θ", 0x6C: "λ", 0x6D: "μ",
    0x73: "σ", 0x53: "Σ", 0x77: "ω", 0x57: "Ω", 0xA3: "≤", 0xB3: "≥", 0xB9: "≠",
    0xB4: "×", 0xB8: "÷", 0xB1: "±", 0xD7: "·", 0xD6: "√", 0xA5: "∞", 0xBB: "≈",
    0xB0: "°", 0xAE: "→", 0xAC: "←", 0xDE: "⇒", 0xDB: "⇔", 0xCE: "∈", 0xC7: "∩",
    0xC8: "∪", 0xF2: "∫", 0xD0: "∠", 0x5E: "⊥", 0x20: " ",
}
SYMBOL_TABLE = {0xF000 + code: char for code, char in SYMBOL_FONT.items()}
SYMBOL_TABLE[ord("¹")] = "≠"   # Symbol 0xB9 decoded as Latin-1
SYMBOL_TABLE[0xF8E7] = None     # arrow extender drawn beside a "→"

ELEMENTS = set("""H He Li Be B C N O F Ne Na Mg Al Si P S Cl Ar K Ca Sc Ti V Cr Mn Fe
    Co Ni Cu Zn Ga Ge As Se Br Kr Rb Sr Y Zr Nb Mo Tc Ru Rh Pd Ag Cd In Sn Sb Te I Xe
    Cs Ba La Ce Pr Nd Pm Sm Eu Gd Tb Dy Ho Er Tm Yb Lu Hf Ta W Re Os Ir Pt Au Hg Tl Pb
    Bi Po At Rn Fr Ra Ac Th Pa U Np Pu""".split())
SUBSCRIPTS = str.maketrans("0123456789", "₀₁₂₃₄₅₆₇₈₉")
FORMULA = re.compile(r"\b(\d*)((?:(?:[A-Z][a-z]?|\((?:[A-Z][a-z]?\d*)+\))\d*)+)(?!\w|\.\d)")


def ocr_page(page: pymupdf.Page, dpi: int, lang: str) -> str:
    pix = page.get_pixmap(dpi=dpi)
    image = Image.open(io.BytesIO(pix.tobytes("png")))
    return pytesseract.image_to_string(image, lang=lang)


def extract_text(pdf_path: Path, dpi: int, lang: str, force_ocr: bool) -> list[str]:
    pages = []
    with pymupdf.open(pdf_path) as doc:
        for number, page in enumerate(doc, start=1):
            text = "" if force_ocr else page.get_text()
            if len(text.strip()) < MIN_TEXT_CHARS:
                print(f"page {number}/{doc.page_count}: OCR", file=sys.stderr)
                text = ocr_page(page, dpi, lang)
            else:
                print(f"page {number}/{doc.page_count}: text layer", file=sys.stderr)
            pages.append(text.strip())
    return pages


def normalize_heading(text: str) -> list[str]:
    """Map a detected heading to a consistent Markdown level.

    Returns the heading line, plus any body text the detector merged into it.
    """
    text = re.sub(r"^\*\*(.*)\*\*$", r"\1", text.strip()).strip()
    text = re.sub(r"\s{2,}", " ", text)
    if not re.search(r"\w", text):
        return []  # decorative icons, e.g. the "?" badge beside question boxes
    if re.match(r"^_?Figure\b", text):
        return [f"**_{text.strip('_')}_**"]  # a caption misread as a heading
    if text[0].islower():
        # Body text misread as a heading, usually because of a drop cap
        # ("onsider ... Cwhen –" → "Consider ... when –").
        if drop_cap := re.search(r"\b([A-Z])(?=[a-z]+\b)", text):
            letter = drop_cap.group(1)
            text = letter + text[:drop_cap.start()] + text[drop_cap.end():]
        return [text]

    # Letter-spaced titles such as "Q U E S T I O N S 1. What is ..."
    rest = ""
    spaced = re.match(r"^((?:[A-Z] ){2,}[A-Z])\b\s*(.*)$", text)
    if spaced:
        text, rest = spaced.group(1).replace(" ", ""), spaced.group(2)

    if chapter := re.match(r"^CHAPTER\s*(\d+)\s+(.*)$", text, re.IGNORECASE):
        line = f"# Chapter {chapter.group(1)}: {chapter.group(2)}"
    elif re.match(r"^\d+\.\d+\.\d+", text):
        line = f"### {text}"
    elif re.match(r"^\d+\.\d+\s", text) or text.lower() in ("what you have learnt", "exercises"):
        line = f"## {text}"
    else:
        line = f"#### {text}"
    return [line, "", rest] if rest else [line]


LIST_ITEM = re.compile(r"^\s*(- |\d+\. )")
CAPTION = re.compile(r"^\*\*_Figure")


def is_paragraph(line: str) -> bool:
    return not (line.startswith(("#", "|")) or LIST_ITEM.match(line) or CAPTION.match(line))


def subscript_formula(match: re.Match) -> str:
    """H2SO4 → H₂SO₄, but only when every symbol is a real element and a digit follows one."""
    coefficient, formula = match.groups()
    symbols = re.findall(r"[A-Z][a-z]?", formula)
    if not re.search(r"[A-Za-z)]\d", formula) or not all(s in ELEMENTS for s in symbols):
        return match.group(0)
    return coefficient + re.sub(r"(?<=[A-Za-z)])\d+", lambda d: d.group(0).translate(SUBSCRIPTS), formula)


def fix_inline(md: str) -> str:
    md = md.translate(SYMBOL_TABLE)
    md = re.sub(r"�\s?", "", md)  # unrenderable bullet glyphs
    md = re.sub(r"</?mark>", "", md)
    # Real superscripts are short (2, n, 2+). Ones wrapping phrases, formulas or lone
    # punctuation come from misread radical signs and fraction bars; unwrap them.
    md = re.sub(r"<sup>([^<]*)</sup>",
                lambda m: m.group(0) if re.fullmatch(r"[\w+−-]{1,3}", m.group(1).replace("_", ""))
                else " " + m.group(1), md)
    # Subscripted math variables: "_p_ 1 _p_ 2 . . ." → "_p_₁ _p_₂ . . ."
    md = re.sub(r"_([a-z])_ (\d+)(?=,| _| \.| [≤≥<>]|\))",
                lambda m: f"_{m.group(1)}_{m.group(2).translate(SUBSCRIPTS)}", md)
    # Bold exercise numbers ("**1.** Express ...") → ordered list items.
    md = re.sub(r"(?m)^\*\*(\d+)\.\*\* ", r"\1. ", md)
    # Text inside figures and equation boxes: one line per <br> segment.
    md = md.replace("<!-- End of picture text -->", "").replace("<br>", "\n")
    # Figure sub-labels like "(a)   (b)   (c)" left over from diagrams.
    md = re.sub(r"(\([a-z]\)\s{2,})+\([a-z]\)\s*", "", md)
    # Equation lines with detached subscripts ("Fe 2 O 3 (s)") → "Fe2O3(s)".
    md = re.sub(r"(?m)^.*→.*$", lambda m: re.sub(r"(?<=[A-Za-z)]) (\d+) ?(?=[A-Z(]|$| )", r"\1", m.group(0)), md)
    return FORMULA.sub(subscript_formula, md)


def clean_markdown(md: str) -> str:
    md = fix_inline(md)
    lines = [line.rstrip() for line in md.splitlines() if line.strip()]
    counts = Counter(line.strip() for line in lines)

    # Each block (heading, paragraph, list item, caption) is one line from here on.
    blocks: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("|"):
            blocks.append(stripped)  # table rows, including the |---| separator
            continue
        if heading := re.match(r"^#+\s+(.*)$", stripped):
            blocks.extend(b for b in normalize_heading(heading.group(1)) if b)
            continue
        if not re.search(r"\w", stripped):
            continue  # stray icon glyphs such as a lone "?"
        # Running page headers that survive footer detection.
        if (counts[stripped] > 1 and len(stripped) < 60
                and not re.match(r"^([-*_|>(]|\d+\.)", stripped)
                and not re.search(r"[→=+×]", stripped)):
            continue
        if is_paragraph(line):
            # Drop inline duplicates of figure captions ("... whip-like **_Figure 7.1(b)_** structure").
            line = re.sub(r"\s*\*\*_Figure [^*]+_\*\*\s*", " ", line).strip()
            # Rejoin a sentence split by a page break or an interleaved figure caption.
            if line[0].islower():
                prev = len(blocks) - 1
                while prev >= 0 and CAPTION.match(blocks[prev]):
                    prev -= 1
                if (prev >= 0 and not blocks[prev].startswith(("#", "|"))
                        and not re.search(r"[.?!:;\"”)]$", blocks[prev])):
                    blocks[prev] += " " + line
                    continue
        blocks.append(line)

    # Before the first section, drop print codes ("1062CH01") and bare chapter numbers,
    # then make a title set as plain text or a minor heading ("REAL NUMBERS") the H1,
    # numbered from the first section heading ("## 1.1 ...").
    first_section = next((i for i, b in enumerate(blocks) if re.match(r"^##+ \d+\.", b)), len(blocks))
    lead = [b for b in blocks[:first_section]
            if not re.fullmatch(r"(#+ )?(\d+|\d{3,5}CH[\d₀-₉]{2})", b)]
    blocks = lead + blocks[first_section:]
    title = lead[0].lstrip("# ") if lead else ""
    if lead and not lead[0].startswith("# ") and title.isupper() and len(title) < 60:
        section = next((re.match(r"^##+ (\d+)\.", b) for b in blocks if re.match(r"^##+ \d+\.", b)), None)
        blocks[0] = f"# Chapter {section.group(1)}: {title}" if section else f"# {title}"

    # Running headers detected as headings ("#### REAL NUMBERS** **<u>1</u>").
    def bare(text: str) -> str:
        return re.sub(r"<[^>]+>|[^a-z ]", "", text.lower()).strip()
    if blocks and blocks[0].startswith("# "):
        title = bare(blocks[0].split(":", 1)[-1])
        blocks = blocks[:1] + [b for b in blocks[1:] if not (b.startswith("#") and bare(b) == title)]

    # Blank line between blocks, except between consecutive list items or table rows.
    result: list[str] = []
    for block in blocks:
        if result and not ((LIST_ITEM.match(block) and LIST_ITEM.match(result[-1]))
                           or (block.startswith("|") and result[-1].startswith("|"))):
            result.append("")
        result.append(block)
    return "\n".join(result) + "\n"


def extract_markdown(pdf_path: Path, dpi: int, lang: str) -> str:
    md = pymupdf4llm.to_markdown(
        str(pdf_path), header=False, footer=False,
        ocr_language=lang, ocr_dpi=dpi, show_progress=False,
    )
    return clean_markdown(md)


def is_math_heavy(pdf_path: Path) -> bool:
    """NCERT file names encode the subject: jemh101 = class 10, English, maths, chapter 1."""
    return bool(re.match(r"^[a-z][a-z](mh|ph)\d{3}", pdf_path.stem))


def extract_latex_markdown(pdf_path: Path) -> str:
    """Markdown with equations as LaTeX, via Marker's OCR models (slow: ~25 s/page)."""
    marker = Path(sys.executable).parent / "marker_single"
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(
            [str(marker), str(pdf_path), "--output_format", "markdown",
             "--output_dir", tmp, "--force_ocr", "--disable_image_extraction"],
            check=True, stdout=subprocess.DEVNULL,
        )
        md = (Path(tmp) / pdf_path.stem / f"{pdf_path.stem}.md").read_text(encoding="utf-8")
    md = re.sub(r"(?m)^(\s*)\d+\. (\d+\. )", r"\1\2", md)  # "1. 1. Prove ..." → "1. Prove ..."
    md = re.sub(r"(?m)^(\s*)- • ", r"\1- ", md)
    md = re.sub(r"(?m)(?<=\S)[ \u00a0]{2,}", " ", md)  # wide gaps Marker leaves around inline math
    md = re.sub(r"(?m)^(\([ivx]+\))+(?=\*\*Fig\.)", "", md)  # "(i)(ii)**Fig. 2.3**" sub-labels
    md = re.sub(r"(\*\*Fig\. [\d.]+\*\*)(?=\S)", r"\1\n\n", md)  # "**Fig. 2.2**This fact ..."
    return clean_markdown(md)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pdfs", type=Path, nargs="*",
                        help=f"input PDF files (default: all PDFs in {INPUT_DIR}/)")
    parser.add_argument("-o", "--output-dir", type=Path, default=OUTPUT_DIR,
                        help=f"directory for output files (default: {OUTPUT_DIR}/)")
    parser.add_argument("--format", choices=("md", "txt"), default="md",
                        help="md: formatted Markdown (OCR only for scanned pages); "
                             "txt: plain text, OCR on every page (default: md)")
    parser.add_argument("--lang", default="eng",
                        help="Tesseract language(s), e.g. eng or eng+hin")
    parser.add_argument("--dpi", type=int, default=300,
                        help="render resolution for OCR (default: 300)")
    parser.add_argument("--use-text-layer", action="store_true",
                        help="txt only: use a page's embedded text when present instead of OCR")
    latex = parser.add_mutually_exclusive_group()
    latex.add_argument("--latex", action="store_true", default=None,
                       help="md only: write equations as LaTeX using Marker (slow); "
                            "default for maths/physics files (NCERT codes like jemh101, keph101)")
    latex.add_argument("--no-latex", dest="latex", action="store_false",
                       help="md only: never use Marker, even for maths/physics files")
    args = parser.parse_args()

    pdfs = args.pdfs or sorted(INPUT_DIR.glob("*.pdf"))
    if not pdfs:
        parser.error(f"no PDF files given or found in {INPUT_DIR}/")
    for pdf in pdfs:
        if not pdf.is_file():
            parser.error(f"file not found: {pdf}")

    args.output_dir.mkdir(parents=True, exist_ok=True)
    for pdf in pdfs:
        print(f"{pdf}:", file=sys.stderr)
        output = args.output_dir / pdf.with_suffix(f".{args.format}").name
        if args.format == "md" and (args.latex if args.latex is not None else is_math_heavy(pdf)):
            print("using Marker for LaTeX equations", file=sys.stderr)
            content = extract_latex_markdown(pdf)
        elif args.format == "md":
            content = extract_markdown(pdf, args.dpi, args.lang)
        else:
            pages = extract_text(pdf, args.dpi, args.lang, not args.use_text_layer)
            content = "\n\n".join(
                f"--- Page {i} ---\n{t}" for i, t in enumerate(pages, 1)) + "\n"
        output.write_text(content, encoding="utf-8")
        print(f"wrote {output}", file=sys.stderr)
        if pdf.resolve().parent == INPUT_DIR:
            PROCESSED_DIR.mkdir(exist_ok=True)
            pdf.rename(PROCESSED_DIR / pdf.name)
            print(f"moved {pdf.name} to {PROCESSED_DIR}/", file=sys.stderr)


if __name__ == "__main__":
    main()
