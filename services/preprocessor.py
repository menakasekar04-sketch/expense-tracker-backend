import json
import logging
import os
import re
import time
from decimal import Decimal, InvalidOperation
from io import BytesIO
from math import isfinite

import pymupdf
from PIL import Image, ImageOps, UnidentifiedImageError

from services.ai_provider import AIProviderError, generate_json

logger = logging.getLogger(__name__)
MAX_RECEIPT_IMAGE_DIMENSION = 4096
MAX_RECEIPT_IMAGE_BYTES = 12 * 1024 * 1024
TOTAL_LINE_PATTERNS = (
    re.compile(
        r"^\s*(?:grand\s+)?total(?:\s*\([^)]*\))?"
        r"(?:\s+(?:amount\s+)?(?:due|payable))?\s*:?\s*"
        r"(?:INR\b|₹|Rs\.?)?\s*([\d][\d,]*(?:\.\d{1,2})?)",
        re.IGNORECASE | re.MULTILINE,
    ),
    re.compile(
        r"^\s*amount\s+(?:due|payable)\s*:?\s*"
        r"(?:INR\b|₹|Rs\.?)?\s*([\d][\d,]*(?:\.\d{1,2})?)",
        re.IGNORECASE | re.MULTILINE,
    ),
)
INR_CURRENCY_PATTERN = re.compile(r"\bINR\b|₹|\bRs\.?", re.IGNORECASE)
FOREIGN_CURRENCY_PATTERN = re.compile(r"\b(?:USD|EUR|GBP|CAD|AUD|JPY)\b|[$€£¥]", re.IGNORECASE)

RECEIPT_PROMPT = """
Extract the purchase details from the provided receipt and return a JSON object
with exactly this shape:
{"expenses":{"title":"...","category":"...","amount":0.0,"description":"..."}}
This app records all amounts in INR. Use the final amount payable, including
taxes and after discounts, not the subtotal. Do not convert foreign currency
or guess an amount: if no INR total is readable, use 0.
Return a short purchase title, the best matching expense category, and a
concise description of the merchant/items and taxes when readable.
"""


def _image_part(image: Image.Image) -> tuple[bytes, str]:
    normalized = ImageOps.exif_transpose(image)
    if "A" in normalized.getbands() or "transparency" in normalized.info:
        rgba = normalized.convert("RGBA")
        rgb = Image.new("RGB", rgba.size, "white")
        rgb.paste(rgba, mask=rgba.getchannel("A"))
    else:
        rgb = normalized.convert("RGB")

    rgb.thumbnail(
        (MAX_RECEIPT_IMAGE_DIMENSION, MAX_RECEIPT_IMAGE_DIMENSION),
        Image.Resampling.LANCZOS,
    )
    while True:
        buffer = BytesIO()
        rgb.save(buffer, format="JPEG", quality=90, optimize=True)
        image_bytes = buffer.getvalue()
        if len(image_bytes) <= MAX_RECEIPT_IMAGE_BYTES:
            return image_bytes, "image/jpeg"

        width, height = rgb.size
        if max(width, height) <= 512:
            raise ValueError("The receipt image is too large to process.")
        rgb.thumbnail(
            (max(1, int(width * 0.8)), max(1, int(height * 0.8))),
            Image.Resampling.LANCZOS,
        )


def _guess_category(text: str) -> str:
    categories = {
        "Food & Dining": ("restaurant", "grocery", "cafe", "food", "bakery"),
        "Transportation": ("fuel", "taxi", "uber", "bus", "metro", "parking"),
        "Healthcare": ("pharmacy", "medicine", "hospital", "clinic"),
        "Bills & Utilities": ("electricity", "water bill", "internet bill", "utility"),
        "Office Supplies": ("notebook", "stationery", "printer paper", "office supply"),
        "Electronics": ("usb", "headphone", "laptop", "charger", "electronic"),
    }
    normalized_text = text.casefold()
    scores = {
        category: sum(normalized_text.count(keyword) for keyword in keywords)
        for category, keywords in categories.items()
    }
    max_score = max(scores.values(), default=0)
    matching_categories = [category for category, score in scores.items() if score == max_score and score > 0]
    return matching_categories[0] if len(matching_categories) == 1 else "Shopping"


def _extract_expense_from_text(text: str) -> dict | None:
    if FOREIGN_CURRENCY_PATTERN.search(text) and not INR_CURRENCY_PATTERN.search(text):
        return None

    amount_matches = []
    for pattern in TOTAL_LINE_PATTERNS:
        for match in pattern.finditer(text):
            try:
                parsed_amount = Decimal(match.group(1).replace(",", ""))
            except InvalidOperation:
                continue
            if parsed_amount > 0:
                amount_matches.append((match.start(), parsed_amount))

    if not amount_matches:
        return None
    amount = max(amount_matches, key=lambda item: item[0])[1]

    merchant = "Receipt"
    for line in text.splitlines():
        candidate = re.sub(r"\s+", " ", line).strip(" -*\t")
        if candidate and not re.match(r"^(?:test\s+receipt|receipt\s+(?:no|number)|invoice)", candidate, re.IGNORECASE):
            merchant = candidate[:80]
            break

    expense = {
        "expenses": {
            "title": f"{merchant} purchase",
            "category": _guess_category(text),
            "amount": float(amount),
            "description": f"Receipt from {merchant}; total INR {amount:.2f}.",
        }
    }
    return _validate_expense_data(expense)


def _get_receipt_part(
    file_path: str,
) -> tuple[str | tuple[bytes, str] | None, dict | None, str | None]:
    extension = os.path.splitext(file_path)[1].lower()

    if extension in {".png", ".jpg", ".jpeg"}:
        try:
            with Image.open(file_path) as image:
                image.load()
                return _image_part(image), None, None
        except (OSError, UnidentifiedImageError, ValueError) as error:
            return None, None, f"Could not prepare receipt image: {error}"

    if extension == ".pdf":
        try:
            with pymupdf.open(file_path) as document:
                if document.needs_pass:
                    return None, None, "Password-protected PDF receipts are not supported."
                if document.page_count < 1:
                    return None, None, "The uploaded PDF contains no readable pages."

                text = "\n".join(page.get_text("text") for page in document).strip()
                if FOREIGN_CURRENCY_PATTERN.search(text) and not INR_CURRENCY_PATTERN.search(text):
                    return None, None, "This app records INR and cannot convert a foreign-currency receipt."
                local_result = _extract_expense_from_text(text)
                if local_result is not None:
                    return None, local_result, None
                if text:
                    return text, None, None

                first_page = document.load_page(0)
                rendered_page = first_page.get_pixmap(dpi=150, alpha=False)
                with Image.open(BytesIO(rendered_page.tobytes("png"))) as image:
                    return _image_part(image), None, None
        except (pymupdf.FileDataError, OSError, RuntimeError, ValueError) as error:
            return None, None, f"Could not read receipt PDF: {error}"

    if extension == ".txt":
        try:
            with open(file_path, "r", encoding="utf-8") as receipt_file:
                text = receipt_file.read().strip()
        except (OSError, UnicodeDecodeError) as error:
            return None, None, f"Could not read receipt text file: {error}"
        if not text:
            return None, None, "The uploaded receipt file is empty."
        if FOREIGN_CURRENCY_PATTERN.search(text) and not INR_CURRENCY_PATTERN.search(text):
            return None, None, "This app records INR and cannot convert a foreign-currency receipt."
        local_result = _extract_expense_from_text(text)
        if local_result is not None:
            return None, local_result, None
        return text, None, None

    return None, None, "Unsupported receipt file type."


def _validate_expense_data(result: object) -> dict | None:
    if not isinstance(result, dict):
        return None
    expense = result.get("expenses")
    if not isinstance(expense, dict):
        return None

    title = expense.get("title")
    category = expense.get("category")
    description = expense.get("description")
    amount = expense.get("amount")
    if not all(isinstance(value, str) and value.strip() for value in (title, category, description)):
        return None
    if isinstance(amount, bool) or not isinstance(amount, (int, float)):
        return None
    if not isfinite(amount) or amount <= 0:
        return None

    return {
        "expenses": {
            "title": title.strip(),
            "category": category.strip(),
            "amount": float(amount),
            "description": description.strip(),
        }
    }


def process_receipt(file_path: str) -> dict:
    receipt_part, local_result, file_error = _get_receipt_part(file_path)
    if file_error:
        return {"error": file_error}
    if local_result is not None:
        logger.info("Receipt total extracted locally without AI")
        return local_result
    if receipt_part is None:
        return {"error": "Could not prepare the uploaded receipt for processing."}

    request_started = time.monotonic()
    try:
        if isinstance(receipt_part, tuple):
            image_bytes, image_mime_type = receipt_part
            receipt_text = "Extract the purchase details from the attached receipt image."
        else:
            image_bytes = None
            image_mime_type = None
            receipt_text = f"Receipt text:\n{receipt_part}"
        output_text = generate_json(
            RECEIPT_PROMPT,
            receipt_text,
            image_bytes=image_bytes,
            image_mime_type=image_mime_type,
            timeout_seconds=30,
            max_completion_tokens=1200,
        )
    except AIProviderError as error:
        logger.warning(
            "%s receipt processing failed: type=%s status=%s detail=%s after %.1f seconds.",
            error.provider_name or "AI provider",
            type(error).__name__,
            error.provider_status,
            str(error),
            time.monotonic() - request_started,
        )
        return {"error": str(error), "http_status": error.http_status}

    logger.info(
        "%s receipt request completed in %.1f seconds",
        os.getenv("CURRENT_AI", "GEMINI").strip().upper() or "GEMINI",
        time.monotonic() - request_started,
    )

    try:
        result = json.loads(output_text)
    except json.JSONDecodeError:
        logger.warning("AI provider returned invalid receipt JSON")
        return {"error": "The AI provider returned receipt details in an invalid format."}

    validated_result = _validate_expense_data(result)
    if validated_result is None:
        logger.warning("AI provider did not return a valid receipt total and expense details")
        return {"error": "The AI provider could not identify a valid total and expense details on this receipt."}
    return validated_result
