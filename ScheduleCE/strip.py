#!/usr/bin/env python3

import argparse
import re
import sys
from typing import Optional
import pymupdf


# Strict and whitespace-tolerant regex patterns for SSN and EIN formatting
SSN_REGEX = re.compile(r"^\d{3}-\d{2}-\d{4}$")
EIN_REGEX = re.compile(r"^\d{2}-\d{7}$")
SSN_LINE_REGEX = re.compile(r"\b\d{3}\s*-\s*\d{2}\s*-\s*\d{4}\b")
EIN_LINE_REGEX = re.compile(r"\b\d{2}\s*-\s*\d{7}\b")

# Supporting forms explicitly referenced by Schedule C and Schedule E
SUPPORTED_FORM_PATTERNS = {
    "8829": ("FORM 8829", "EXPENSES FOR BUSINESS USE OF YOUR HOME"),
    "4562": ("FORM 4562", "DEPRECIATION AND AMORTIZATION"),
    "8582": ("FORM 8582", "PASSIVE ACTIVITY LOSS LIMITATIONS"),
    "4835": ("FORM 4835", "FARM RENTAL INCOME AND EXPENSES"),
}

TARGET_STATEMENT_REFS = (
    "SCHEDULE C",
    "SCHEDULE E",
    "FORM 8829",
    "FORM 4562",
    "FORM 8582",
    "FORM 4835",
)


def classify_page(
    page: pymupdf.Page, prev_statement_type: Optional[str] = None
) -> tuple[bool, str, Optional[str]]:
    """
    Detects if a page belongs to Schedule C, Schedule E, their ProConnect/Lacerte
    overflow/continuation statements, or supporting forms explicitly referenced
    on Schedule C/E (Forms 8829, 4562, 8582, 4835).

    Returns (is_match, doc_type, active_statement_type_for_next_page).
    """
    rect = page.rect
    header_rect = pymupdf.Rect(0, 0, rect.width, rect.height * 0.22)
    header_text = page.get_text("text", clip=header_rect).upper()
    full_text = page.get_text("text").upper()

    # 1. Check Overflow / Continuation Statements first (can span multiple pages)
    if "STATEMENT" in header_text:
        has_target_ref = any(ref in full_text for ref in TARGET_STATEMENT_REFS)
        if has_target_ref:
            if "SCHEDULE C" in full_text:
                return True, "C", "C"
            if "SCHEDULE E" in full_text:
                return True, "E", "E"
            for form_code in ("8829", "4562", "8582", "4835"):
                if f"FORM {form_code}" in full_text:
                    return True, form_code, form_code

        # Carry forward only if this is an explicit continuation page without another form header
        has_other_form = bool(
            re.search(r"\b(SCHEDULE\s+[A-DF-Z1-9]|FORM\s+(?!1040\b)\d{3,4})\b", full_text)
        )
        if prev_statement_type and ("CONTINUED" in header_text or not has_other_form):
            return True, prev_statement_type, prev_statement_type

        return False, "", None

    # 2. Schedule C (Page 1 & Page 2)
    is_c = (
        ("SCHEDULE C" in header_text and "PROFIT OR LOSS FROM BUSINESS" in header_text)
        or "SCHEDULE C (FORM 1040)" in header_text
        or ("SCHEDULE C" in header_text and ("PAGE 2" in header_text or "PART III" in header_text))
    )
    if is_c:
        return True, "C", None

    # 3. Schedule E (Page 1 & Page 2)
    is_e = (
        ("SCHEDULE E" in header_text and "SUPPLEMENTAL INCOME AND LOSS" in header_text)
        or "SCHEDULE E (FORM 1040)" in header_text
        or (
            "SCHEDULE E" in header_text
            and ("PAGE 2" in header_text or "PART II" in header_text or "PARTNERSHIPS AND S CORPORATIONS" in header_text)
        )
    )
    if is_e:
        return True, "E", None

    # 4. Supporting Forms explicitly referenced by Schedule C / E
    for form_code, (form_tag, form_title) in SUPPORTED_FORM_PATTERNS.items():
        if form_tag in header_text and (
            form_title in header_text
            or "OMB NO." in header_text
            or "ATTACHMENT SEQUENCE" in header_text
            or "PAGE 2" in header_text
        ):
            return True, form_code, None

    return False, "", None


def clean_and_redact_page(page: pymupdf.Page, sched_type: str):
    """
    Removes interactive form annotations and applies precise PII redactions.
    Preserves Schedule C Business Name/Address (Lines C & E), Schedule E Property
    Addresses, and Schedule E Part II Partnership/S-Corp entity names.
    """
    rect = page.rect

    # 1. Delete all form field widgets and annotations (ProConnect interactive layer fix)
    for widget in list(page.widgets()):
        page.delete_widget(widget)
    for annot in list(page.annots()):
        page.delete_annot(annot)

    # 2. Top Header Redaction (Taxpayer Name, SSN & Identifying Number Strip)
    header_strip = pymupdf.Rect(0, 0, rect.width, rect.height * 0.18)
    top_anchors = [
        "Social security number",
        "Identifying number",
        "Name of proprietor",
        "Name(s) shown on return",
        "ATTACHMENT SEQUENCE NO.",
        "OMB No.",
    ]
    anchor_boxes = []

    for anchor in top_anchors:
        matches = page.search_for(anchor, clip=header_strip)
        anchor_boxes.extend(matches)

    if anchor_boxes:
        max_y = max(box.y1 for box in anchor_boxes) + 25.0
        page.add_redact_annot(
            pymupdf.Rect(0, 0, rect.width, min(max_y, rect.height * 0.20)),
            fill=(0, 0, 0),
        )
    else:
        page.add_redact_annot(
            pymupdf.Rect(0, 0, rect.width, rect.height * 0.12),
            fill=(0, 0, 0),
        )

    # 3. Target Schedule C Line D (Employer ID number)
    if sched_type == "C":
        for match in page.search_for("Employer ID number"):
            ein_box = pymupdf.Rect(match.x0, match.y0 - 2.0, rect.width, match.y1 + 14.0)
            page.add_redact_annot(ein_box, fill=(0, 0, 0))

    # 4. Label-Based Redactions for Body Items (EIN & SSN Labels)
    for match in page.search_for("Employer identification number"):
        if sched_type == "E":
            # On Schedule E Page 2 Line 28 Col (d), redact vertically down the EIN column
            # so Columns (e) and (f) headers/checkboxes to the right are preserved.
            col_box = pymupdf.Rect(
                max(0.0, match.x0 - 4.0),
                match.y0 - 2.0,
                min(rect.width, match.x1 + 14.0),
                min(rect.height, match.y1 + 135.0),
            )
            page.add_redact_annot(col_box, fill=(0, 0, 0))
        else:
            label_box = pymupdf.Rect(match.x0, match.y0 - 2.0, rect.width, match.y1 + 18.0)
            page.add_redact_annot(label_box, fill=(0, 0, 0))

    for match in page.search_for("Social security number"):
        label_box = pymupdf.Rect(match.x0, match.y0 - 2.0, rect.width, match.y1 + 18.0)
        page.add_redact_annot(label_box, fill=(0, 0, 0))

    # 5. Regex Scanning Fallback (Purges standalone or split-token SSNs/EINs anywhere on page)
    words = page.get_text("words")
    for w in words:
        text = w[4].strip()
        if SSN_REGEX.match(text) or EIN_REGEX.match(text):
            word_rect = pymupdf.Rect(w[0] - 2, w[1] - 2, w[2] + 2, w[3] + 2)
            page.add_redact_annot(word_rect, fill=(0, 0, 0))

    # Line-level regex sweep catches hyphen-split spans (e.g. "12" "-" "3456789")
    text_dict = page.get_text("dict")
    for block in text_dict.get("blocks", []):
        for line in block.get("lines", []):
            spans = line.get("spans", [])
            line_text = "".join(s.get("text", "") for s in spans)
            if SSN_LINE_REGEX.search(line_text) or EIN_LINE_REGEX.search(line_text):
                for s in spans:
                    stext = s.get("text", "").strip()
                    if re.search(r"\d", stext) and len(stext) <= 12:
                        sbbox = pymupdf.Rect(s["bbox"])
                        page.add_redact_annot(
                            pymupdf.Rect(sbbox.x0 - 1, sbbox.y0 - 1, sbbox.x1 + 1, sbbox.y1 + 1),
                            fill=(0, 0, 0),
                        )

    # 6. Execute permanent vector & text stream purging
    page.apply_redactions()


def extract_and_redact_schedules(input_pdf_path: str, output_pdf_path: str):
    """
    Extracts Schedule C, Schedule E, their overflow statements, and explicitly
    referenced supporting forms (8829, 4562, 8582, 4835), applying permanent
    vector stream redactions.
    """
    if input_pdf_path == "-":
        pdf_data = sys.stdin.buffer.read()
        if not pdf_data:
            sys.stderr.write("No PDF stream received on stdin.\n")
            sys.exit(0)
        src_doc = pymupdf.open(stream=pdf_data, filetype="pdf")
    else:
        src_doc = pymupdf.open(input_pdf_path)

    matched_pages = []
    prev_statement_type: Optional[str] = None

    # 1. Scan and detect target pages
    for idx, page in enumerate(src_doc):
        is_match, doc_type, prev_statement_type = classify_page(page, prev_statement_type)
        if is_match:
            matched_pages.append({
                "src_index": idx,
                "sched_type": doc_type,
            })

    if not matched_pages:
        sys.stderr.write(f"No Schedule C or Schedule E pages found in '{input_pdf_path}'.\n")
        src_doc.close()
        sys.exit(0)

    # 2. Slice matched pages into target document
    dst_doc = pymupdf.open()
    for item in matched_pages:
        dst_doc.insert_pdf(src_doc, from_page=item["src_index"], to_page=item["src_index"])

    src_doc.close()

    # 3. Apply annotations cleanup and redactions
    for idx, page in enumerate(dst_doc):
        meta = matched_pages[idx]
        clean_and_redact_page(page, sched_type=meta["sched_type"])

    # 4. Save sanitized PDF to disk or stdout stream
    if output_pdf_path == "-":
        sys.stdout.buffer.write(dst_doc.tobytes(garbage=4, deflate=True))
        sys.stdout.buffer.flush()
    else:
        dst_doc.save(output_pdf_path, garbage=4, deflate=True)
        page_nums = [m["src_index"] + 1 for m in matched_pages]
        doc_types = [m["sched_type"] for m in matched_pages]
        sys.stderr.write(
            f"Success! Extracted {len(matched_pages)} page(s) "
            f"(Source Pages: {page_nums}, Types: {doc_types}) -> '{output_pdf_path}'.\n"
        )

    dst_doc.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Sanitize ProConnect/Lacerte Schedule C and Schedule E PDF exports."
    )
    parser.add_argument(
        "input_pdf",
        nargs="?",
        default="-",
        help="Path to input PDF (or '-' for stdin)",
    )
    parser.add_argument(
        "output_pdf",
        nargs="?",
        default="sanitized_schedules.pdf",
        help="Path for output PDF (or '-' for stdout)",
    )

    args = parser.parse_args()

    extract_and_redact_schedules(
        input_pdf_path=args.input_pdf,
        output_pdf_path=args.output_pdf,
    )