import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from decimal import Decimal, DecimalException, InvalidOperation, ROUND_HALF_UP
from pathlib import Path

try:
    import pdfplumber
except ModuleNotFoundError:
    pdfplumber = None


SHIPPING_FEE_KEYWORDS = ("配送费", "运费", "快递费", "快件费", "物流费", "邮费", "运输费")

INVOICE_NUMBER_PATTERN = re.compile(
    r"发\s*票\s*号\s*码\s*[：:]\s*([0-9]{8,20})"
)
INVOICE_NUMBER_LABEL_PATTERN = re.compile(r"发\s*票\s*号\s*码\s*[：:]")
INVOICE_CODE_PATTERN = re.compile(r"发\s*票\s*代\s*码\s*[：:]?\s*([0-9]{12}|[0-9]{10})(?![0-9])")
STANDALONE_20_DIGIT_PATTERN = re.compile(r"(?<![0-9])([0-9]{20})(?![0-9])")
VERIFICATION_PLATFORM_MARKERS = (
    "国家税务总局全国增值税发票查验平台",
    "https://inv-veri.chinatax.gov.cn/index.html",
)
VERIFICATION_RESULT_MARKERS = ("查验次数", "查验时间")
NON_INVOICE_TITLES = (
    "材料验收单", "材料领用单", "验收单", "验收表", "领用单", "领用表",
    "采购申请单", "采购申请表", "付款申请单", "付款申请表", "费用报销单", "报销单", "报销表",
    "送货单", "收货单", "出库单", "入库单", "对账单", "报价单", "报价表",
    "采购合同", "购销合同", "销售合同", "产品说明书", "使用说明书", "检测报告", "检验报告", "合格证",
)
INVOICE_CONTENT_MARKERS = (
    "发票号码", "发票代码", "价税合计", "电子发票", "电子普通发票", "电子专用发票",
    "增值税普通发票", "增值税专用发票", "通用机打发票", "定额发票",
    "机动车销售统一发票", "二手车销售统一发票",
)


def _invoice_number_candidates(text: str) -> list[str]:
    source = text or ""
    labeled_candidates = sorted(set(INVOICE_NUMBER_PATTERN.findall(source)))
    if labeled_candidates or not INVOICE_NUMBER_LABEL_PATTERN.search(source):
        return labeled_candidates
    wrapped_candidates = sorted(set(STANDALONE_20_DIGIT_PATTERN.findall(source)))
    return wrapped_candidates if len(wrapped_candidates) == 1 else []


def _is_verification_report_text(text: str) -> bool:
    source = text or ""
    return (
        any(marker in source for marker in VERIFICATION_PLATFORM_MARKERS)
        and any(marker in source for marker in VERIFICATION_RESULT_MARKERS)
    )


def _has_original_invoice_title(text: str) -> bool:
    lines = [re.sub(r"\s+", "", line) for line in text.splitlines() if line.strip()]
    title = re.compile(r"^(?P<prefix>[\u4e00-\u9fff]{0,12})(?:电子(?:普通|专用)?发票|增值税(?:电子)?(?:普通|专用)?发票|(?:普通|专用)发票|机动车销售统一发票|二手车销售统一发票|通用机打发票|定额发票)")
    for index, line in enumerate(lines):
        matched = title.match(line)
        if not matched or any(marker in matched["prefix"] for marker in ("类型", "票种", "查验", "平台", "结果", "报告")):
            continue
        if line[matched.end():].startswith(("查验", "查询")):
            continue
        if index and re.fullmatch(r"(?:发票类型|发票种类|票种)[：:]?", lines[index - 1]):
            continue
        return True
    return False


def clean_project_name(value: str) -> str:
    value = (value or "").strip()
    while value.startswith("*"):
        closing = value.find("*", 1)
        if closing < 0:
            break
        value = value[closing + 1 :]
    return value.strip()


def normalize_product_and_specification(name: str, specification: str) -> tuple[str, str]:
    """Apply stable invoice-layout corrections after extracting a detail row."""
    product = clean_project_name(name)
    specification = (specification or "").strip()
    corrections = {
        ("阀门内丝管", "不锈钢 6分"): ("阀门 不锈钢内丝管", "6分"),
        ("微型", "4芯公缆 4芯"): ("微型 4芯公缆", "4芯"),
    }
    return corrections.get((product, specification), (product, specification))


def safe_filename_component(value: str) -> str:
    """Return a Windows-safe filename component without altering source data."""
    replacements = str.maketrans({
        "<": "＜",
        ">": "＞",
        ":": "：",
        '"': "＂",
        "/": "／",
        "\\": "＼",
        "|": "｜",
        "?": "？",
        "*": "",
    })
    cleaned = (value or "").strip().translate(replacements).rstrip(". ")
    return cleaned or "未命名项目"


def _merge_detail_into_row(row: dict, amount: Decimal, tax: Decimal) -> None:
    merged_amount = Decimal(row["net_amount"]) + amount
    merged_tax = Decimal(row["tax"]) + tax
    row["net_amount"] = format(merged_amount, ".2f")
    row["tax"] = format(merged_tax, ".2f")
    row["amount"] = format(merged_amount + merged_tax, ".2f")


def _is_shipping_fee(detail: dict) -> bool:
    name = str(detail.get("name") or "")
    specification = str(detail.get("spec") or "").strip()
    # Some issuers repeat the product name and label the charge in the spec.
    # Only a standalone fee label in that column identifies a fee row.
    return specification in SHIPPING_FEE_KEYWORDS or any(keyword in name for keyword in SHIPPING_FEE_KEYWORDS)


def build_rows(sequence: int, seller: str, details: list[dict]) -> list[dict]:
    rows = []
    latest_normal_row = None
    for detail in details:
        amount = Decimal(str(detail.get("amount") or "0"))
        tax = Decimal(str(detail.get("tax") or "0"))
        if _is_shipping_fee(detail):
            if latest_normal_row is None:
                raise ValueError("fee detail has no previous normal detail")
            _merge_detail_into_row(latest_normal_row, amount, tax)
            continue
        zero_tax_discount_candidate = (
            amount < 0
            and tax == 0
            and not str(detail.get("quantity") or "").strip()
            and not str(detail.get("unit") or "").strip()
        )
        if zero_tax_discount_candidate:
            if latest_normal_row is None:
                raise ValueError("discount detail has no previous normal detail")
            product_name, _ = normalize_product_and_specification(
                str(detail.get("name") or ""), str(detail.get("spec") or "")
            )
            if product_name != latest_normal_row["product_name"]:
                raise ValueError("zero-tax discount detail does not match previous normal detail")
            _merge_detail_into_row(latest_normal_row, amount, tax)
            continue
        if amount < 0 and tax < 0:
            if latest_normal_row is None:
                raise ValueError("discount detail has no previous normal detail")
            _merge_detail_into_row(latest_normal_row, amount, tax)
            continue
        product_name, specification = normalize_product_and_specification(
            str(detail.get("name") or ""), str(detail.get("spec") or "")
        )
        quantity = str(detail.get("quantity") or "").strip() or "1"
        latest_normal_row = {
            "sequence": sequence,
            "product_name": product_name,
            "spec": specification,
            "unit": str(detail.get("unit") or ""),
            "quantity": quantity,
            "net_amount": format(amount, ".2f"),
            "tax": format(tax, ".2f"),
            "amount": format(amount + tax, ".2f"),
            "manufacturer": seller or "",
        }
        rows.append(latest_normal_row)
    return rows


def verify_invoice(
    grand_total: Decimal, detail_total: Decimal, excel_total: Decimal
) -> dict:
    values = [grand_total, detail_total, excel_total]
    return {
        "status": "passed" if grand_total == detail_total == excel_total else "failed",
        "grand_total": str(grand_total),
        "detail_total": str(detail_total),
        "excel_total": str(excel_total),
    }


def build_rename_plan(pairs, sequences=None):
    """Create a dry-run-only rename plan, using sequential defaults when omitted."""
    plan = []
    explicit_sequences = iter(sequences) if sequences is not None else None
    for index, (source, project) in enumerate(pairs, 1):
        sequence = next(explicit_sequences) if explicit_sequences is not None else index
        source_path = Path(source)
        destination = source_path.with_name(
            f"{sequence}. {safe_filename_component(project)}.pdf"
        )
        plan.append(
            {
                "source": str(source_path),
                "destination": str(destination),
                "status": "ready",
            }
        )
    return _validate_combined_rename_plan(plan)


def _path_key(path):
    return str(Path(path).resolve()).casefold()


def _rename_recovery_directories(parents):
    return sorted({path for parent in parents for path in Path(parent).glob(".invoice-rename-*")
                   if path.is_dir() and any(path.iterdir())})


def _validate_combined_rename_plan(entries):
    """Allow an occupied name only when its unique occupant will move too."""
    validated = [dict(entry) for entry in entries]
    sources, destinations = {}, {}
    for entry in validated:
        source, destination = _path_key(entry["source"]), _path_key(entry["destination"])
        entry.pop("reason", None)
        entry["status"] = "unchanged" if source == destination else "ready"
        sources.setdefault(source, []).append(entry)
        destinations.setdefault(destination, []).append(entry)
    for groups, reason in ((sources, "改名计划包含重复来源"), (destinations, "多个文件使用同一目标名称")):
        for group in groups.values():
            if len(group) < 2:
                continue
            for entry in group:
                entry.update(status="collision", reason=reason)
    recovery = _rename_recovery_directories({Path(e["source"]).parent for e in validated})
    if recovery:
        for entry in validated:
            entry.update(status="collision", reason="恢复未完成，请保留并核对恢复目录：" + str(recovery[0]))
        return validated
    # Propagate external/blocked occupants through dependent chains. Cycles
    # whose destinations are otherwise unique remain valid for staged apply.
    changed = True
    while changed:
        changed = False
        for entry in validated:
            if entry["status"] != "ready" or not os.path.lexists(entry["destination"]):
                continue
            occupants = sources.get(_path_key(entry["destination"]), [])
            if len(occupants) != 1 or occupants[0]["status"] != "ready":
                entry.update(status="collision", reason="目标名称已被不参与本批改名或无法移动的文件占用")
                changed = True
    return validated


def _move_without_overwrite(source, destination):
    source, destination = Path(source), Path(destination)
    if os.name == "nt":
        # Windows rename fails atomically if the destination already exists.
        source.rename(destination)
    else:
        # POSIX rename replaces files. Exclusive hard-link creation preserves
        # the same no-overwrite guarantee within this one-filesystem batch.
        os.link(source, destination)
        try:
            source.unlink()
        except OSError:
            destination.unlink()
            raise


def _apply_rename_entries(entries):
    """Recheck, stage and publish a batch, reversing moves on normal failures."""
    validated = _validate_combined_rename_plan(entries)
    for entry, checked in zip(entries, validated):
        entry.update(checked)
    invalid_sources = [entry for entry in entries if not Path(entry["source"]).is_file()
                       or Path(entry["source"]).is_symlink()]
    if invalid_sources:
        return [
            _exception(
                entry["source"],
                "rename",
                f"rename aborted because source is missing or not a regular file: {entry['source']}",
            )
            for entry in invalid_sources
        ]
    collisions = [entry for entry in entries if entry["status"] == "collision"]
    if collisions:
        return [_exception(e["source"], "rename", e["reason"]) for e in collisions]
    moving = [entry for entry in entries if entry["status"] == "ready"]
    staging, transfers, completed = {}, [], []
    errors = []
    rollback_failed = False
    try:
        for index, entry in enumerate(moving):
            parent = Path(entry["source"]).resolve().parent
            if parent not in staging:
                staging[parent] = Path(tempfile.mkdtemp(prefix=".invoice-rename-", dir=parent))
            transfers.append((entry, staging[parent] / f"{index}.pdf"))
        # Persist names and hashes before moving the first source. If the
        # process is killed, the next preview stops at this recovery directory.
        for parent, directory in staging.items():
            manifest = [{"source": str(Path(entry["source"]).resolve()),
                         "destination": str(Path(entry["destination"]).resolve()),
                         "staged": str(staged),
                         "sha256": hashlib.sha256(Path(entry["source"]).read_bytes()).hexdigest()}
                        for entry, staged in transfers if staged.parent == directory]
            (directory / "recovery.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        for entry, staged in transfers:
            source = Path(entry["source"])
            _move_without_overwrite(source, staged)
            completed.append((source, staged))
        for entry, staged in transfers:
            destination = Path(entry["destination"])
            _move_without_overwrite(staged, destination)
            completed.append((staged, destination))
        for entry in moving:
            entry["status"] = "renamed"
    except OSError as exc:
        errors.append(_exception("", "rename", "批量改名未完成：" + str(exc)))
        for source, destination in reversed(completed):
            try:
                _move_without_overwrite(destination, source)
            except OSError as rollback_error:
                rollback_failed = True
                errors.append(_exception(str(destination), "rename", "恢复未完成：" + str(rollback_error)))
    finally:
        for directory in staging.values():
            try:
                if rollback_failed or any(p.name != "recovery.json" for p in directory.iterdir()):
                    errors.append(_exception("", "rename", "恢复未完成，请保留并核对恢复目录：" + str(directory)))
                    continue
                (directory / "recovery.json").unlink(missing_ok=True)
                directory.rmdir()
            except OSError as cleanup_error:
                errors.append(_exception("", "rename", "恢复目录清理未完成：" + str(directory) + "；" + str(cleanup_error)))
    return errors


def record_filename_project(record: dict) -> str:
    """Use the first emitted row so filename and workbook share one product name."""
    rows = record.get("rows") or []
    if rows:
        return str(rows[0].get("product_name") or "")
    details = record.get("details") or []
    return clean_project_name(str(details[0].get("name") or "")) if details else ""


def _exception(pdf_path, field, message):
    return {"pdf": str(pdf_path), "field": field, "message": message}


def _duplicate_invoice_issues(records):
    """Flag same-batch copies using the ticket's identity, not the PDF name."""
    by_number = {}
    for record in records:
        number = str(record.get("invoice_number") or "").strip()
        if re.fullmatch(r"[0-9]{8,20}", number):
            by_number.setdefault(number, []).append(record)

    def issue(description, group):
        paths = [Path(record["pdf"]) for record in group]
        labels = [path.name for path in paths]
        if len(set(labels)) != len(labels):
            labels = [str(path) for path in paths]
        files = "\n".join(f"- {label}" for label in labels)
        return _exception("", "duplicate_invoice", f"{description}\n{files}")

    issues = []
    for number, group in by_number.items():
        if len(group) < 2:
            continue
        if len(number) == 20:
            issues.append(issue(f"重复发票 · 票号 {number}", group))
            continue

        by_code = {}
        for record in group:
            code = str(record.get("invoice_code") or "").strip()
            key = code if re.fullmatch(r"(?:[0-9]{10}|[0-9]{12})", code) else None
            by_code.setdefault(key, []).append(record)
        if None in by_code:
            issues.append(issue(f"疑似重复发票 · 票号 {number} 相同，部分文件缺少可核对的发票代码", group))
            continue
        for code, copies in by_code.items():
            if len(copies) > 1:
                issues.append(issue(f"重复发票 · 票号 {number}，发票代码 {code}", copies))
    return issues


def _as_decimal(value):
    return Decimal(str(value).replace(",", "").replace("¥", "").replace("￥", ""))


def _extract_seller(text):
    labels_normalized = re.sub(r"(?<=[\u4e00-\u9fff])[ \t]+(?=[\u4e00-\u9fff])", "", text)
    markers = list(re.finditer(r"\u540d\u79f0\s*[:\uff1a]\s*", labels_normalized))
    if len(markers) < 2:
        return ""
    return labels_normalized[markers[1].end() :].splitlines()[0].strip()


def _is_seller_label_residue(value: str) -> bool:
    return bool(re.fullmatch(r"[\u8d2d\u9500\u4e70\u5356\u65b9\s]+", value or ""))


def _visual_rows(words: list[dict], tolerance: float = 5) -> list[list[dict]]:
    """Group nearby extracted words into visual rows without changing PDF values."""
    rows = []
    for word in sorted(words, key=lambda item: (item["top"], item["x0"])):
        for row in rows:
            if abs(row[0]["top"] - word["top"]) <= tolerance:
                row.append(word)
                break
        else:
            rows.append([word])
    return [sorted(row, key=lambda item: item["x0"]) for row in rows]


def _seller_label_words(words: list[dict]) -> list[dict]:
    """Find complete or split Name labels while preserving their page coordinates."""
    labels = []
    for row in _visual_rows(words):
        for start in range(len(row)):
            label_text = ""
            for end in range(start, min(start + 3, len(row))):
                label_text += str(row[end].get("text", "")).strip()
                if label_text in {"\u540d\u79f0:", "\u540d\u79f0\uff1a"}:
                    labels.append({
                        "x0": row[start]["x0"],
                        "x1": row[end]["x1"],
                        "top": row[start]["top"],
                        "bottom": row[end]["bottom"],
                    })
                    break
    return labels


def _select_seller_label(labels: list[dict]) -> dict:
    """Choose the right seller label for side-by-side or stacked invoice layouts."""
    horizontal_span = max(label["x0"] for label in labels) - min(label["x0"] for label in labels)
    if horizontal_span > 80:
        return max(labels, key=lambda label: (label["x0"], label["top"]))
    return max(labels, key=lambda label: (label["top"], label["x0"]))


def _extract_seller_from_words(words: list[dict]) -> str:
    labels = _seller_label_words(words)
    if not labels:
        return ""
    label = _select_seller_label(labels)
    candidates = [
        word for word in words
        if word["x0"] >= label["x1"] - 5
        and abs(word["top"] - label["top"]) <= 4
        and str(word.get("text", "")).strip()
    ]
    candidate = "".join(
        str(word["text"]).strip()
        for word in sorted(candidates, key=lambda word: word["x0"])
    )
    return "" if _is_seller_label_residue(candidate) else candidate


def _extract_grand_total(text):
    match = re.search(
        r"\u4ef7\s*\u7a0e\s*\u5408\s*\u8ba1.*?[\uff08(]\s*\u5c0f\s*\u5199\s*[\uff09)]\s*[\u00a5\uffe5]?\s*(-?[\d,]+\.\d{2})",
        text,
        flags=re.DOTALL,
    )
    return _as_decimal(match.group(1)) if match else None


def _extract_grand_total_from_words(words: list[dict]):
    """Read a small-sum total when PDF text order separates its label and value."""
    for index, word in enumerate(words):
        text = str(word.get("text", ""))
        match = re.search(
            r"(?:\u5c0f\u5199[\uff09)])?\s*[\u00a5\uffe5]\s*(-?[\d,]+\.\d{2})", text
        )
        if match and "\u5c0f\u5199" in text:
            return _as_decimal(match.group(1))
        if "\u5c0f\u5199" not in text:
            continue
        midpoint = (word["top"] + word["bottom"]) / 2
        for candidate in words[index + 1 :]:
            candidate_midpoint = (candidate["top"] + candidate["bottom"]) / 2
            if abs(candidate_midpoint - midpoint) > 5:
                continue
            match = re.search(r"[\u00a5\uffe5]\s*(-?[\d,]+\.\d{2})", str(candidate.get("text", "")))
            if match:
                return _as_decimal(match.group(1))
    return None


def _split_merged_quantity_price(value: str, amount: Decimal):
    """Return the one quantity/price split that exactly reproduces amount."""
    candidates = []
    value = str(value).strip()
    for index in range(1, len(value)):
        quantity_text, unit_price_text = value[:index], value[index:]
        try:
            quantity = Decimal(quantity_text)
            unit_price = Decimal(unit_price_text)
        except InvalidOperation:
            continue
        if quantity <= 0 or unit_price <= 0:
            continue
        if (quantity * unit_price).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        ) == amount:
            candidates.append((quantity_text, unit_price_text))
    return candidates[0] if len(candidates) == 1 else None


def _invoice_detail_lines(text):
    lines = [line.strip() for line in text.splitlines()]
    header_markers = ("\u9879\u76ee\u540d\u79f0", "\u8d27\u7269\u6216\u5e94\u7a0e\u52b3\u52a1\u3001\u670d\u52a1\u540d\u79f0")
    start = next(
        (index for index, line in enumerate(lines) if any(marker in line for marker in header_markers)),
        None,
    )
    if start is None:
        return []
    result = []
    previous_was_detail = False
    for line in lines[start + 1 :]:
        if re.match(r"\u5408\s*\u8ba1", line) or "\u4ef7\u7a0e\u5408\u8ba1" in line:
            break
        if line.startswith("*"):
            result.append([line, ""])
            previous_was_detail = True
        elif result and previous_was_detail and re.fullmatch(r"[-.A-Za-z0-9]+", line):
            # pdfplumber can split a long alphanumeric specification onto its
            # own visual line. Preserve it only as an adjacent continuation;
            # later alphanumeric seller fields (for example taxpayer IDs) are
            # not part of this detail row.
            result[-1][1] += line
            previous_was_detail = False
        else:
            previous_was_detail = False
    return result


def _join_wrapped_name_parts(parts: list[str]) -> str:
    result = ""
    for part in parts:
        part = part.strip()
        if not part:
            continue
        latin_brand = re.fullmatch(r"[（(]([A-Za-z0-9][A-Za-z0-9._+-]*)[）)]", part)
        if latin_brand:
            part = f"({latin_brand.group(1)})"
        if result and re.search(r"[A-Za-z0-9)]$", result) and not re.match(r"[,，。:：;；)）]", part):
            result += " "
        result += part
    return result


def _join_wrapped_name_words(words: list[dict]) -> str:
    result = ""
    for row in _visual_rows(words, tolerance=4):
        row_result = ""
        previous = None
        for word in sorted(row, key=lambda item: item["x0"]):
            part = _join_wrapped_name_parts([str(word["text"])])
            gap = float(word["x0"]) - float(previous.get("x1", previous["x0"])) if previous else 0
            # Preserve visible spaces within a visual line, including Chinese
            # followed by a size. A split *category* is still one prefix.
            if row_result and gap > 2 and row_result.count("*") % 2 == 0:
                row_result += " "
            row_result += part
            previous = word
        result += row_result
    return result


def _join_wrapped_column_words(words: list[dict]) -> str:
    """Reconstruct a wrapped non-name detail field in visual reading order."""
    return "".join(
        str(word["text"]).strip()
        for word in sorted(words, key=lambda word: (word["top"], word["x0"]))
    )


def _summary_labels(words):
    """Find total labels by visual row, including spaced 小 计."""
    found = []
    for row in _visual_rows(words, tolerance=4):
        left = sorted((w for w in row if float(w.get("x0", -1)) < 192), key=lambda w: w["x0"])
        tokens = [re.sub(r"\s+", "", str(w.get("text", ""))) for w in left]
        for i, token in enumerate(tokens):
            label = token + tokens[i + 1] if token in {"小", "合"} and i + 1 < len(tokens) and tokens[i + 1] == "计" else token
            if label in {"小计", "合计", "合"}:
                found.append((label, left[i]["top"]))
                break
    return found


def _wrapped_detail_continuations(page_words: list[list[dict]]) -> list[dict]:
    """Return name/spec suffixes from detail rows wrapped within invoice columns."""
    continuations = []
    for words in page_words:
        starts = sorted(
            (
                word for word in words
                if str(word.get("text", "")).startswith("*")
                and DETAIL_COLUMN_BOUNDS["name"][0]
                <= float(word.get("x0", -1))
                < DETAIL_COLUMN_BOUNDS["name"][1]
            ),
            key=lambda word: word["top"],
        )
        for index, start in enumerate(starts):
            next_top = starts[index + 1]["top"] if index + 1 < len(starts) else float("inf")
            summary_tops = [top for _, top in _summary_labels(words) if top > start["bottom"]]
            summary_tops += [word["top"] for word in words if word["top"] > start["bottom"] and "价税合计" in str(word.get("text", ""))]
            end_top = min([next_top, *summary_tops])
            wrapped = [
                word for word in words
                if word["top"] > start["bottom"] and word["top"] < end_top
            ]
            start_midpoint = (start["top"] + start["bottom"]) / 2
            inline_name_words = [
                word
                for word in sorted(words, key=lambda word: word["x0"])
                if word is not start
                and word["x0"] >= start["x1"] - 1
                and word["x0"] < 119
                and word.get("x1", word["x0"]) <= 119
                and abs(((word["top"] + word["bottom"]) / 2) - start_midpoint) <= 4
            ]
            name_words = [
                word for word in wrapped
                if word["x0"] < 119
                and (word["x0"] + word.get("x1", word["x0"])) / 2 < 119
            ]
            spec_words = [word for word in wrapped if 119 <= word["x0"] < 192]
            unit_words = [
                word for word in wrapped
                if DETAIL_COLUMN_BOUNDS["unit"][0] <= word["x0"] < DETAIL_COLUMN_BOUNDS["unit"][1]
            ]
            continuations.append({
                "name": _join_wrapped_name_words(name_words),
                "inline_name": _join_wrapped_name_words(inline_name_words),
                "full_name": _join_wrapped_name_words([start, *inline_name_words, *name_words]),
                "inline_spec": _join_wrapped_name_words([
                    word for word in words
                    if word is not start
                    and start["x1"] - 1 <= word["x0"] < DETAIL_COLUMN_BOUNDS["spec"][1]
                    and word not in inline_name_words
                    and abs(((word["top"] + word["bottom"]) / 2) - start_midpoint) <= 4
                ]),
                "spec": "".join(str(word["text"]) for word in spec_words),
                "unit": _join_wrapped_column_words(unit_words),
            })
    return continuations


def _apply_detail_continuation(detail, continuation, text_spec_continuation):
    if continuation["inline_name"] and "\u4ef7\u7a0e\u5408\u8ba1" not in continuation["full_name"]:
        detail["name"] = continuation["full_name"]
        inline_name = continuation["inline_name"]
        if "inline_spec" in continuation:
            # Whitespace tokenization can place an ordinary name fragment in
            # spec. Coordinates, rather than that token split, own the fields.
            detail["spec"] = continuation["inline_spec"]
            text_spec_continuation = ""
        elif detail["spec"].startswith(inline_name):
            detail["spec"] = detail["spec"][len(inline_name) :].lstrip()
    elif "\u4ef7\u7a0e\u5408\u8ba1" not in continuation["full_name"]:
        detail["name"] += continuation["name"]
    if (
        continuation["spec"]
        and continuation["spec"] != text_spec_continuation
        and not detail["spec"].endswith(continuation["spec"])
    ):
        detail["spec"] += continuation["spec"]
    if continuation.get("unit"):
        detail["unit"] += continuation["unit"]


DETAIL_COLUMN_BOUNDS = {
    "name": (0, 119),
    "spec": (119, 192),
    "unit": (192, 240),
    "quantity": (240, 334),
    "unit_price": (334, 406),
    "amount": (406, 446),
    "tax_rate": (446, 551),
    "tax": (551, float("inf")),
}


def _positioned_column_text(words: list[dict], column: str) -> str:
    left, right = DETAIL_COLUMN_BOUNDS[column]
    selected = [
        word for word in words
        if left <= float(word.get("x0", -1)) < right and str(word.get("text", "")).strip()
    ]
    return "".join(
        str(word["text"]).strip()
        for word in sorted(selected, key=lambda word: (word["top"], word["x0"]))
    )


def _recover_left_edge_amount(words: list[dict], quantity: str, unit_price: str):
    candidates = [
        word for word in words
        if 405 <= float(word.get("x0", -1)) < 406
        and str(word.get("text", "")).strip()
    ]
    if len(candidates) != 1:
        return None
    try:
        candidate_amount = _as_decimal(candidates[0]["text"])
        parsed_quantity = Decimal(quantity)
        parsed_unit_price = Decimal(unit_price)
    except (InvalidOperation, KeyError):
        return None
    if not all(
        value.is_finite()
        for value in (candidate_amount, parsed_quantity, parsed_unit_price)
    ):
        return None
    if candidate_amount <= 0 or parsed_quantity <= 0 or parsed_unit_price <= 0:
        return None
    try:
        cent_exact = (parsed_quantity * parsed_unit_price).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        ) == candidate_amount
    except DecimalException:
        return None
    if not cent_exact:
        return None
    return candidate_amount


def _character_segments(chars: list[dict], row_midpoint: float) -> list[str]:
    selected = sorted(
        (
            char for char in chars
            if DETAIL_COLUMN_BOUNDS["quantity"][0] <= float(char.get("x0", -1))
            < DETAIL_COLUMN_BOUNDS["unit_price"][1]
            and abs(((char["top"] + char["bottom"]) / 2) - row_midpoint) <= 5
        ),
        key=lambda char: char["x0"],
    )
    if not selected:
        return []
    segments = [str(selected[0]["text"])]
    previous = selected[0]
    for char in selected[1:]:
        gap = float(char["x0"]) - float(previous.get("x1", previous["x0"]))
        if gap > 2:
            segments.append(str(char["text"]))
        else:
            segments[-1] += str(char["text"])
        previous = char
    return segments


def _parse_positioned_detail(words: list[dict], chars: list[dict]):
    """Parse one visual invoice row, allowing a quantity/price token split by glyph gap."""
    starts = [
        word for word in words
        if str(word.get("text", "")).startswith("*")
        and DETAIL_COLUMN_BOUNDS["name"][0] <= float(word.get("x0", -1)) < DETAIL_COLUMN_BOUNDS["name"][1]
    ]
    if not starts:
        return None
    start = min(starts, key=lambda word: word["top"])
    row_midpoint = (start["top"] + start["bottom"]) / 2
    inline_words = [
        word for word in words
        if abs(((word["top"] + word["bottom"]) / 2) - row_midpoint) <= 5
    ]
    name = str(start["text"]).strip()
    amount_text = _positioned_column_text(inline_words, "amount")
    tax_text = _positioned_column_text(inline_words, "tax")
    rate = _positioned_column_text(inline_words, "tax_rate")
    quantity = _positioned_column_text(inline_words, "quantity")
    unit_price = _positioned_column_text(inline_words, "unit_price")
    if not name.startswith("*") or not tax_text:
        return None
    if not rate.endswith("%") and rate not in {"免税", "不征税"}:
        return None
    try:
        tax = _as_decimal(tax_text)
    except InvalidOperation:
        return None
    if amount_text:
        try:
            amount = _as_decimal(amount_text)
        except InvalidOperation:
            return None
        amount_words = [
            word for word in inline_words
            if DETAIL_COLUMN_BOUNDS["amount"][0] <= float(word.get("x0", -1))
            < DETAIL_COLUMN_BOUNDS["amount"][1]
        ]
        if not amount_words:
            return None
        amount_word = amount_words[0]
        row_midpoint = (amount_word["top"] + amount_word["bottom"]) / 2
        if not unit_price:
            segments = _character_segments(chars, row_midpoint)
            if len(segments) == 2:
                candidate = _split_merged_quantity_price("".join(segments), amount)
                if candidate == tuple(segments):
                    quantity, unit_price = candidate
            if not unit_price:
                candidate = _split_merged_quantity_price(quantity, amount)
                if candidate:
                    quantity, unit_price = candidate
    else:
        unit_price = _positioned_column_text(
            [
                word for word in inline_words
                if float(word.get("x0", -1)) < 405
            ],
            "unit_price",
        )
        amount = _recover_left_edge_amount(inline_words, quantity, unit_price)
        if amount is None:
            return None
    try:
        if Decimal(quantity) <= 0 or Decimal(unit_price) <= 0:
            return None
    except InvalidOperation:
        return None
    specification = _positioned_column_text(words, "spec")
    if not specification:
        unit_words = [
            word for word in inline_words
            if DETAIL_COLUMN_BOUNDS["unit"][0] <= float(word.get("x0", -1))
            < DETAIL_COLUMN_BOUNDS["unit"][1]
        ]
        if unit_words:
            unit_left = min(word["x0"] for word in unit_words)
            specification = "".join(
                str(word["text"]).strip()
                for word in sorted(
                    (
                        word for word in inline_words
                        if word is not start
                        and word["x0"] >= start["x1"] - 1
                        and word["x0"] < unit_left
                    ),
                    key=lambda word: word["x0"],
                )
            )
    return {
        "name": name,
        "spec": specification,
        "unit": _positioned_column_text(words, "unit"),
        "quantity": quantity,
        "amount": format(amount, ".2f"),
        "tax": format(tax, ".2f"),
    }


def _positioned_details(page_words: list[list[dict]], page_chars: list[list[dict]]):
    details = []
    for words, chars in zip(page_words, page_chars):
        continuations = _wrapped_detail_continuations([words])
        starts = sorted(
            (
                word for word in words
                if str(word.get("text", "")).startswith("*")
                and DETAIL_COLUMN_BOUNDS["name"][0]
                <= float(word.get("x0", -1))
                < DETAIL_COLUMN_BOUNDS["name"][1]
            ),
            key=lambda word: word["top"],
        )
        for index, start in enumerate(starts):
            next_top = starts[index + 1]["top"] if index + 1 < len(starts) else float("inf")
            summary_tops = [top for _, top in _summary_labels(words) if top > start["bottom"]]
            summary_tops += [word["top"] for word in words if word["top"] > start["bottom"] and "价税合计" in str(word.get("text", ""))]
            end_top = min([next_top, *summary_tops])
            row_words = [
                word for word in words
                if word["top"] >= start["top"] - 2 and word["top"] < end_top
            ]
            detail = _parse_positioned_detail(row_words, chars)
            if detail is not None:
                if index < len(continuations):
                    _apply_detail_continuation(detail, continuations[index], "")
                details.append(detail)
    return details


def _parse_detail_line(line, spec_continuation=""):
    tokens = line.split()
    if len(tokens) < 4 or not tokens[0].startswith("*"):
        return None
    try:
        amount = _as_decimal(tokens[-3])
        tax = _as_decimal(tokens[-1])
    except (InvalidOperation, IndexError):
        return None
    if not tokens[-2].endswith("%") and tokens[-2] not in {"\u514d\u7a0e", "\u4e0d\u5f81\u7a0e"}:
        return None

    prefix = tokens[1:-3]
    detail = {
        "name": tokens[0],
        "spec": "",
        "unit": "",
        "quantity": "",
        "amount": format(amount, ".2f"),
        "tax": format(tax, ".2f"),
    }
    if len(prefix) >= 3:
        try:
            Decimal(prefix[-1])
            Decimal(prefix[-2])
        except InvalidOperation:
            return None
        detail["spec"] = " ".join(prefix[:-3])
        if spec_continuation:
            if not detail["spec"]:
                return None
            detail["spec"] += spec_continuation
        detail["unit"] = prefix[-3]
        detail["quantity"] = prefix[-2]
    elif len(prefix) == 2:
        try:
            Decimal(prefix[-1])
            Decimal(prefix[-2])
        except InvalidOperation:
            return None
        detail["quantity"] = prefix[-2]
    elif prefix:
        return None
    return detail


def _parse_detail_with_coordinates(line, continuation, words, chars):
    detail = _parse_detail_line(line, continuation)
    if detail is not None:
        return detail

    tokens = line.split()
    if len(tokens) < 5 or not re.fullmatch(r"[0-9]+\.[0-9]+", tokens[-4]):
        return None
    # Identify this same visual row before using its glyphs. A match on the
    # amount alone would mix up repeated products or equal-priced items.
    matching = [row for row in _visual_rows(words, tolerance=4)
                if [word["text"] for word in row] == tokens]
    if len(matching) != 1:
        return None
    merged_word = matching[0][-4]
    left, right = DETAIL_COLUMN_BOUNDS["quantity"][0], DETAIL_COLUMN_BOUNDS["unit_price"][1]
    if not left <= merged_word["x0"] < merged_word["x1"] <= right:
        return None
    midpoint = (merged_word["top"] + merged_word["bottom"]) / 2
    segments = _character_segments(chars, midpoint)
    if len(segments) != 2 or "".join(segments) != tokens[-4]:
        return None
    try:
        split = _split_merged_quantity_price(tokens[-4], _as_decimal(tokens[-3]))
    except DecimalException:
        return None
    if split != tuple(segments):
        return None
    tokens[-4:-3] = split
    return _parse_detail_line(" ".join(tokens), continuation)


def _multipage_details(page_texts, page_words, page_chars, pdf_path):
    details, exceptions = [], []
    markers = ("项目名称", "货物或应税劳务、服务名称")
    for page_index, (text, words, chars) in enumerate(zip(page_texts, page_words, page_chars)):
        if not any(marker in text for marker in markers):
            if any(marker in text for marker in INVOICE_CONTENT_MARKERS):
                exceptions.append(_exception(pdf_path, "details", f"第 {page_index + 1} 页发票明细表头无法识别"))
            continue
        lines = _invoice_detail_lines(text)
        page_details = []
        for line, continuation in lines:
            detail = _parse_detail_with_coordinates(line, continuation, words, chars)
            if detail is None:
                exceptions.append(_exception(pdf_path, "detail", f"第 {page_index + 1} 页明细无法识别: {line}"))
            else:
                page_details.append(detail)
        wrapped = _wrapped_detail_continuations([words])
        if page_details and len(page_details) == len(lines) == len(wrapped):
            for detail, (_, continuation), positioned in zip(page_details, lines, wrapped):
                _apply_detail_continuation(detail, positioned, continuation)
        elif not lines:
            page_details = _positioned_details([words], [chars])
        else:
            exceptions.append(_exception(pdf_path, "details", f"第 {page_index + 1} 页明细与坐标无法唯一对应"))
        if not page_details:
            exceptions.append(_exception(pdf_path, "details", f"第 {page_index + 1} 页没有可识别明细"))
            continue
        if page_index and details:
            header_rows = [row for row in _visual_rows(words, tolerance=4)
                           if any(marker in "".join(str(w.get("text", "")) for w in sorted(row, key=lambda w: w["x0"])) for marker in markers)]
            starts = [w for w in words if str(w.get("text", "")).startswith("*") and 0 <= float(w.get("x0", -1)) < 119]
            if len(header_rows) != 1 or not starts:
                exceptions.append(_exception(pdf_path, "details", f"第 {page_index + 1} 页续行边界无法确定"))
            else:
                header_bottom = max(w.get("bottom", w["top"]) for w in header_rows[0])
                first_top = min(w["top"] for w in starts)
                prefix = [w for w in words if header_bottom < w["top"] < first_top]
                if prefix:
                    if any(float(w.get("x0", -1)) < 0 or float(w.get("x1", w.get("x0", -1))) > 119 for w in prefix):
                        exceptions.append(_exception(pdf_path, "details", f"第 {page_index + 1} 页首条明细前存在无法唯一归属的续行"))
                    else:
                        details[-1]["name"] += _join_wrapped_name_words(prefix)
        subtotals = [top for label, top in _summary_labels(words) if label == "小计"]
        if subtotals:
            if len(subtotals) != 1:
                exceptions.append(_exception(pdf_path, "detail_total", f"第 {page_index + 1} 页小计不唯一"))
            else:
                money = sorted((w for w in words if float(w.get("x0", -1)) >= 300 and abs(w["top"] - subtotals[0]) <= 10 and re.fullmatch(r"[¥￥]?-?\d+\.\d{2}", str(w.get("text", "")))), key=lambda w: w["x0"])
                if len(money) != 2:
                    exceptions.append(_exception(pdf_path, "detail_total", f"第 {page_index + 1} 页小计金额和税额无法唯一识别"))
                else:
                    net = sum((_as_decimal(d["amount"]) for d in page_details), Decimal("0.00"))
                    tax = sum((_as_decimal(d["tax"]) for d in page_details), Decimal("0.00"))
                    if (net, tax) != tuple(_as_decimal(str(w["text"]).lstrip("¥￥")) for w in money):
                        exceptions.append(_exception(pdf_path, "detail_total", f"第 {page_index + 1} 页明细与小计不一致"))
        details.extend(page_details)
    return details, exceptions


def extract_pdf_record(pdf_path, sequence):
    """Read an invoice PDF and return a record plus explicit parse exceptions."""
    pdf_path = Path(pdf_path)
    exceptions = []
    try:
        with pdfplumber.open(pdf_path) as pdf:
            page_texts = [page.extract_text() or "" for page in pdf.pages]
            text = "\n".join(page_texts)
            page_words = [getattr(page, "extract_words", lambda: [])() for page in pdf.pages]
            page_chars = [getattr(page, "chars", []) for page in pdf.pages]
            seller_words = [
                word
                for words in page_words
                for word in words
            ]
            tables = [table for page in pdf.pages for table in page.extract_tables()]
    except Exception as error:  # pdfplumber exposes several parser-specific errors.
        return None, [_exception(pdf_path, "pdf", f"unable to read PDF: {error}")]

    invoice_numbers = _invoice_number_candidates(text)
    if len(invoice_numbers) != 1:
        exceptions.append(
            _exception(
                pdf_path,
                "invoice_number",
                f"required unique invoice number could not be parsed; found {len(invoice_numbers)}",
            )
        )

    text_seller = _extract_seller(text)
    word_seller = _extract_seller_from_words(seller_words)
    seller = word_seller or text_seller
    if _is_seller_label_residue(seller):
        seller = ""
    if not seller:
        exceptions.append(_exception(pdf_path, "seller", "required seller could not be parsed"))

    grand_total = _extract_grand_total(text) or _extract_grand_total_from_words(seller_words)
    if grand_total is None:
        exceptions.append(_exception(pdf_path, "grand_total", "required grand total could not be parsed"))

    details = []
    if len(page_texts) == 1:
        continuations = _wrapped_detail_continuations(page_words)
        for index, (line, spec_continuation) in enumerate(_invoice_detail_lines(text)):
            detail = _parse_detail_with_coordinates(line, spec_continuation, page_words[0], page_chars[0])
            if detail is None:
                exceptions.append(_exception(pdf_path, "detail", f"required detail values could not be parsed: {line}"))
            else:
                if index < len(continuations):
                    _apply_detail_continuation(detail, continuations[index], spec_continuation)
                details.append(detail)
    if len(page_texts) > 1:
        details, page_exceptions = _multipage_details(page_texts, page_words, page_chars, pdf_path)
        exceptions.extend(page_exceptions)
    if not details and len(page_texts) == 1:
        details = _positioned_details(page_words, page_chars)
        if details:
            exceptions = [
                exception for exception in exceptions
                if exception["field"] not in {"detail", "details"}
            ]
    if not details:
        exceptions.append(_exception(pdf_path, "details", "required detail rows could not be parsed"))

    # Keep table extraction in this path so invoice layouts that expose only tables
    # are still inspected without inventing values from unstructured data.
    if not tables:
        exceptions.append(_exception(pdf_path, "tables", "no PDF table could be extracted"))

    if exceptions:
        return None, exceptions

    detail_total = sum(
        (_as_decimal(detail["amount"]) + _as_decimal(detail["tax"]) for detail in details),
        Decimal("0.00"),
    )
    if detail_total != grand_total:
        return None, [_exception(pdf_path, "detail_total", f"明细含税合计 {detail_total:.2f} 与票面价税合计 {grand_total:.2f} 不一致")]
    try:
        rows = build_rows(sequence, seller, details)
    except ValueError as error:
        return None, [_exception(pdf_path, "details", str(error))]
    invoice_number = invoice_numbers[0]
    legacy_codes = set(INVOICE_CODE_PATTERN.findall(text)) if len(invoice_number) != 20 else set()
    return (
        {
            "pdf": str(pdf_path),
            "sequence": sequence,
            "seller": seller,
            "invoice_number": invoice_number,
            **({"invoice_code": legacy_codes.pop()} if len(legacy_codes) == 1 else {}),
            "grand_total": format(grand_total, ".2f"),
            "detail_total": format(detail_total, ".2f"),
            "details": details,
            "rows": rows,
        },
        [],
    )


def classify_pdf_document(pdf_path):
    """Skip only positively identified non-invoices, never failed invoice parses."""
    pdf_path = Path(pdf_path)
    try:
        with pdfplumber.open(pdf_path) as pdf:
            texts = [page.extract_text() or "" for page in pdf.pages]
    except Exception as error:
        return {"kind": "unknown", "reason": f"无法读取 PDF：{error}；未跳过，请检查文件。"}
    kinds, titles, conflicts = [], [], []
    for page_number, text in enumerate(texts, 1):
        compact = re.sub(r"\s+", "", text)
        heading = [re.sub(r"\s+", "", line) for line in text.splitlines() if line.strip()][:6]
        title = next((title for title in NON_INVOICE_TITLES
                      if any(len(line) <= 80 and not re.search(r"[：:*¥￥]", line)
                             and re.search(re.escape(title) + r"(?:[（(][^（）()]{0,30}[）)])?$", line)
                             for line in heading)), None)
        if _is_verification_report_text(compact):
            if _has_original_invoice_title(text):
                kinds.append("unknown")
                conflicts.append(str(page_number))
            else:
                kinds.append("verification_report")
        elif (_has_original_invoice_title(text)
              or any(marker in compact for marker in INVOICE_CONTENT_MARKERS)
              or ("购买方" in compact and "销售方" in compact)
              or ("税率" in compact and "税额" in compact and "合计" in compact)
              or any("发票" in line for line in heading)):
            kinds.append("invoice")
        elif title:
            kinds.append("non_invoice")
            if title not in titles:
                titles.append(title)
        else:
            kinds.append("unknown")
    if not kinds or "unknown" in kinds:
        pages = "、".join(str(index) for index, kind in enumerate(kinds, 1) if kind == "unknown")
        location = f"第 {pages} 页无文本或类型不明" if pages else "没有可读取的页面"
        if conflicts:
            location += "；第 " + "、".join(conflicts) + " 页同时出现原票标题与查验报告标记，不能自动排除"
        return {"kind": "unknown", "reason": f"无法确认 PDF 类型（{location}）；未跳过，请检查是否为扫描件或不支持的发票。"}
    # An invoice mixed with known forms/reports still needs complete validation.
    if "invoice" in kinds:
        return {"kind": "invoice", "reason": "检测到发票特征，继续完整识别与校验。"}
    if all(kind == "verification_report" for kind in kinds):
        return {"kind": "verification_report", "reason": "发票查验报告，不属于待处理发票。"}
    return {"kind": "non_invoice", "reason": "明确的非发票文档：" + "、".join(titles)}


def is_verification_report_pdf(pdf_path):
    """Keep the legacy interface while sharing the conservative classification."""
    return classify_pdf_document(pdf_path)["kind"] == "verification_report"


def _rename_status(source: Path, destination: Path) -> str:
    if source.resolve() == destination.resolve():
        return "unchanged"
    return "collision" if destination.exists() else "ready"


def _pdf_sort_key(path: Path):
    match = re.match(r"^(\d+)\.\s*", path.name)
    if match:
        return (0, int(match.group(1)), path.name.casefold())
    return (1, 0, path.name.casefold())


def _selected_pdfs(arguments):
    selected = [Path(path) for path in arguments.pdf]
    if arguments.pdf_dir:
        selected.extend(Path(arguments.pdf_dir).glob("*.pdf"))
    return sorted(set(selected), key=_pdf_sort_key)


def _load_records(path):
    with Path(path).open(encoding="utf-8") as records_file:
        data = json.load(records_file)
    return data if isinstance(data, dict) else {"records": data}


def _load_excel_totals(path):
    with Path(path).open(encoding="utf-8") as totals_file:
        raw_totals = json.load(totals_file)
    nested_totals = raw_totals.get("sequences")
    sequence_totals = nested_totals if isinstance(nested_totals, dict) else raw_totals
    return {
        "sequences": {
            str(sequence): _as_decimal(total) for sequence, total in sequence_totals.items()
        },
        "acceptance_footer_total": (
            _as_decimal(raw_totals["acceptance_footer_total"])
            if raw_totals.get("acceptance_footer_total") is not None
            else None
        ),
        "issue_footer_total": (
            _as_decimal(raw_totals["issue_footer_total"])
            if raw_totals.get("issue_footer_total") is not None
            else None
        ),
    }


def _verify_records(records, excel_totals):
    verification = []
    exceptions = []
    for record in records:
        sequence = record.get("sequence")
        excel_total = excel_totals.get(str(sequence))
        if excel_total is None:
            exceptions.append(
                _exception(record.get("pdf", ""), "excel_total", f"missing total for sequence {sequence}")
            )
            continue
        result = verify_invoice(
            _as_decimal(record["grand_total"]),
            _as_decimal(record["detail_total"]),
            excel_total,
        )
        result["sequence"] = sequence
        if result["status"] == "failed":
            result["reason"] = "grand_total, detail_total, and excel_total must match exactly to the cent"
        verification.append(result)
    return verification, exceptions


def _verify_batch(records, acceptance_footer_total, issue_footer_total):
    pdf_grand_total_sum = sum(
        (_as_decimal(record["grand_total"]) for record in records), Decimal("0.00")
    )
    result = {
        "status": "passed",
        "pdf_grand_total_sum": format(pdf_grand_total_sum, ".2f"),
        "acceptance_footer_total": (
            format(acceptance_footer_total, ".2f")
            if acceptance_footer_total is not None
            else None
        ),
        "issue_footer_total": (
            format(issue_footer_total, ".2f") if issue_footer_total is not None else None
        ),
    }
    exceptions = []
    for name, footer_total in (
        ("acceptance", acceptance_footer_total),
        ("issue", issue_footer_total),
    ):
        if footer_total is None:
            exceptions.append(_exception("", "footer_total", f"missing {name} footer total"))
        elif footer_total != pdf_grand_total_sum:
            exceptions.append(
                _exception(
                    "",
                    "footer_total",
                    f"{name} footer total must match the PDF grand-total sum exactly to the cent",
                )
            )
    if exceptions:
        result["status"] = "failed"
    return result, exceptions


def _write_json(payload, report_path=None):
    rendered = json.dumps(payload, ensure_ascii=False, indent=2)
    if report_path:
        report = Path(report_path)
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text(rendered + "\n", encoding="utf-8")
    sys.stdout.write(rendered + "\n")


def _extend_unique_exceptions(target, additions):
    existing = {
        (item.get("pdf"), item.get("field"), item.get("message"))
        for item in target
    }
    for item in additions:
        key = (item.get("pdf"), item.get("field"), item.get("message"))
        if key not in existing:
            target.append(item)
            existing.add(key)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Extract invoice PDFs without unsafe default actions.")
    parser.add_argument("command", nargs="?", choices=("preview", "rename", "extract", "verify"), default="preview")
    parser.add_argument("--pdf", action="append", default=[], help="selected invoice PDF; repeat for more files")
    parser.add_argument("--pdf-dir", help="directory containing selected invoice PDFs")
    parser.add_argument("--records", help="JSON report produced by preview or extract")
    parser.add_argument("--excel-totals", help="JSON object mapping sequence to Excel total")
    parser.add_argument("--report", help="optional path to write the JSON result")
    parser.add_argument("--apply", action="store_true", help="required before rename mutates any PDF")
    arguments = parser.parse_args(argv)

    payload = {
        "records": [],
        "rename_plan": [],
        "exceptions": [],
        "verification": [],
        "skipped_files": [],
    }
    if arguments.command == "verify":
        if not arguments.records or not arguments.excel_totals:
            parser.error("verify requires --records and --excel-totals")
        source = _load_records(arguments.records)
        payload["records"] = source.get("records", [])
        payload["skipped_files"] = source.get("skipped_files", [])
        excel_totals = _load_excel_totals(arguments.excel_totals)
        payload["verification"], exceptions = _verify_records(
            payload["records"], excel_totals["sequences"]
        )
        payload["batch_verification"], batch_exceptions = _verify_batch(
            payload["records"],
            excel_totals["acceptance_footer_total"],
            excel_totals["issue_footer_total"],
        )
        payload["exceptions"].extend(source.get("exceptions", []))
        payload["exceptions"].extend(exceptions)
        payload["exceptions"].extend(batch_exceptions)
        _extend_unique_exceptions(payload["exceptions"], _duplicate_invoice_issues(payload["records"]))
        if any(item.get("field") == "duplicate_invoice" for item in payload["exceptions"]):
            payload["batch_verification"]["status"] = "failed"
        _write_json(payload, arguments.report)
        return 0

    if arguments.command == "rename" and arguments.records:
        source = _load_records(arguments.records)
        payload["records"] = source.get("records", [])
        payload["skipped_files"] = source.get("skipped_files", [])
        _extend_unique_exceptions(payload["exceptions"], source.get("exceptions", []))
    else:
        pdf_paths = _selected_pdfs(arguments)
        parents = {path.parent for path in pdf_paths}
        if arguments.pdf_dir:
            parents.add(Path(arguments.pdf_dir))
        for recovery in _rename_recovery_directories(parents):
            payload["exceptions"].append(_exception("", "rename", "恢复未完成，请保留并核对恢复目录：" + str(recovery)))
        invoice_paths = []
        for pdf_path in pdf_paths:
            classification = classify_pdf_document(pdf_path)
            if classification["kind"] in ("non_invoice", "verification_report"):
                payload["skipped_files"].append({"pdf": str(pdf_path), **classification})
            elif classification["kind"] == "unknown":
                payload["exceptions"].append(_exception(pdf_path, "document_type", classification["reason"]))
            else:
                invoice_paths.append(pdf_path)
        if not pdf_paths:
            payload["exceptions"].append({"pdf": "", "field": "pdf", "message": "no PDF files selected"})
        if payload["skipped_files"] and not invoice_paths and not payload["exceptions"]:
            payload["exceptions"].append(_exception("", "pdf", "未发现可处理发票；全部 PDF 均为明确的非发票，请选择包含完整发票的目录。"))
        for sequence, pdf_path in enumerate(invoice_paths, 1):
            record, exceptions = extract_pdf_record(pdf_path, sequence)
            _extend_unique_exceptions(payload["exceptions"], exceptions)
            if record is not None:
                payload["records"].append(record)

    _extend_unique_exceptions(payload["exceptions"], _duplicate_invoice_issues(payload["records"]))
    pairs = [
        (Path(record["pdf"]), record_filename_project(record))
        for record in payload["records"]
    ]
    payload["rename_plan"] = build_rename_plan(
        pairs, [record["sequence"] for record in payload["records"]]
    )
    payload["rename_plan"] = _validate_combined_rename_plan(payload["rename_plan"])

    if (arguments.command == "rename" and arguments.apply
            and not any(item.get("field") == "duplicate_invoice" for item in payload["exceptions"])):
        payload["exceptions"].extend(_apply_rename_entries(payload["rename_plan"]))

    _write_json(payload, arguments.report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
