import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from io import BytesIO
from unittest.mock import MagicMock, patch

from bson import ObjectId
from fastapi import HTTPException, UploadFile
from PIL import Image
import pymupdf

import routes.expense_transactions as expense_routes
from services.ai_provider import AIProviderError
from services.preprocessor import process_receipt


class ReceiptProcessingTests(unittest.IsolatedAsyncioTestCase):
    def test_text_pdf_extracts_inr_total_without_ai_or_poppler(self):
        receipt_text = """SAMPLE STORE
Receipt No: TEST-0002
Subtotal 1135.60
CGST 9% 102.20
SGST 9% 102.20
TOTAL (INR)
1340.00
"""
        with tempfile.TemporaryDirectory() as temp_dir:
            pdf_path = os.path.join(temp_dir, "receipt.pdf")
            document = pymupdf.open()
            page = document.new_page()
            page.insert_text((72, 72), receipt_text)
            document.save(pdf_path)
            document.close()

            with (
                patch.dict(os.environ, {"CURRENT_AI": "OPENAI", "OPENAI_API_KEY": ""}),
                patch("services.preprocessor.generate_json") as mock_generate_json,
            ):
                result = process_receipt(pdf_path)

        self.assertEqual(result["expenses"]["amount"], 1340.0)
        self.assertEqual(result["expenses"]["category"], "Shopping")
        self.assertIn("SAMPLE STORE", result["expenses"]["title"])
        mock_generate_json.assert_not_called()

    def test_scanned_pdf_is_rendered_with_pymupdf(self):
        receipt_result = {
            "expenses": {
                "title": "Scanned receipt",
                "category": "Shopping",
                "amount": 1340.0,
                "description": "Total INR 1340.00",
            }
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            pdf_path = os.path.join(temp_dir, "scanned-receipt.pdf")
            image_buffer = BytesIO()
            Image.new("RGB", (20, 20), color="white").save(image_buffer, format="PNG")
            document = pymupdf.open()
            document.new_page().insert_image(
                pymupdf.Rect(50, 50, 200, 200),
                stream=image_buffer.getvalue(),
            )
            document.save(pdf_path)
            document.close()

            with (
                patch.dict(os.environ, {"CURRENT_AI": "OPENAI", "OPENAI_API_KEY": "test-key"}),
                patch(
                    "services.preprocessor.generate_json",
                    return_value=json.dumps(receipt_result),
                ) as mock_generate_json,
            ):
                result = process_receipt(pdf_path)

        self.assertEqual(result, receipt_result)
        self.assertTrue(mock_generate_json.call_args.kwargs["image_bytes"])
        self.assertEqual(mock_generate_json.call_args.kwargs["image_mime_type"], "image/jpeg")

    def test_foreign_currency_text_is_not_saved_as_inr(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            text_path = os.path.join(temp_dir, "receipt.txt")
            with open(text_path, "w", encoding="utf-8") as receipt_file:
                receipt_file.write("SAMPLE STORE\nTOTAL $10.00\n")

            with (
                patch.dict(os.environ, {"CURRENT_AI": "OPENAI", "OPENAI_API_KEY": ""}),
                patch("services.preprocessor.generate_json") as mock_generate_json,
            ):
                result = process_receipt(text_path)

        self.assertIn("cannot convert a foreign-currency receipt", result["error"])
        mock_generate_json.assert_not_called()

    def test_image_receipt_uses_openai_and_validates_total(self):
        receipt_result = {
            "expenses": {
                "title": "Sample Store purchase",
                "category": "Food",
                "amount": 660.8,
                "description": "Receipt total including taxes",
            }
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            image_path = os.path.join(temp_dir, "receipt.png")
            Image.new("RGB", (1, 1), color="white").save(image_path)
            with (
                patch.dict(os.environ, {"CURRENT_AI": "OPENAI", "OPENAI_API_KEY": "test-key"}),
                patch(
                    "services.preprocessor.generate_json",
                    return_value=json.dumps(receipt_result),
                ) as mock_generate_json,
            ):
                result = process_receipt(image_path)

        self.assertEqual(result, receipt_result)
        self.assertEqual(mock_generate_json.call_args.kwargs["image_mime_type"], "image/jpeg")
        self.assertEqual(
            mock_generate_json.call_args.kwargs["max_completion_tokens"],
            1200,
        )
        self.assertTrue(mock_generate_json.call_args.kwargs["image_bytes"])

    def test_large_image_is_resized_and_compressed_before_provider_request(self):
        receipt_result = {
            "expenses": {
                "title": "Sample Store purchase",
                "category": "Food",
                "amount": 660.8,
                "description": "Receipt total including taxes",
            }
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            image_path = os.path.join(temp_dir, "large-receipt.png")
            Image.new("RGB", (5000, 3000), color="white").save(image_path)
            with (
                patch.dict(os.environ, {"CURRENT_AI": "GEMINI", "GEMINI_API_KEY": "test-key"}),
                patch(
                    "services.preprocessor.generate_json",
                    return_value=json.dumps(receipt_result),
                ) as mock_generate_json,
            ):
                result = process_receipt(image_path)

        image_bytes = mock_generate_json.call_args.kwargs["image_bytes"]
        self.assertEqual(result, receipt_result)
        self.assertEqual(mock_generate_json.call_args.kwargs["image_mime_type"], "image/jpeg")
        self.assertLessEqual(len(image_bytes), 12 * 1024 * 1024)
        with Image.open(BytesIO(image_bytes)) as normalized:
            self.assertLessEqual(max(normalized.size), 4096)

    def test_missing_key_does_not_call_openai(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            image_path = os.path.join(temp_dir, "receipt.png")
            Image.new("RGB", (1, 1), color="white").save(image_path)
            with patch.dict(os.environ, {"CURRENT_AI": "OPENAI", "OPENAI_API_KEY": ""}):
                result = process_receipt(image_path)

        self.assertIn("OPENAI_API_KEY", result["error"])

    def test_gemini_provider_error_is_returned_as_receipt_processing_error(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            text_path = os.path.join(temp_dir, "receipt.txt")
            with open(text_path, "w", encoding="utf-8") as receipt_file:
                receipt_file.write("Sample Store\nItems: lunch\nINR total is unreadable")

            with (
                patch.dict(os.environ, {"CURRENT_AI": "GEMINI", "GEMINI_API_KEY": "test-key"}),
                patch(
                    "services.preprocessor.generate_json",
                    side_effect=AIProviderError(
                        "GEMINI rejected the request (HTTP 400).",
                        provider_status=400,
                        provider_name="GEMINI",
                    ),
                ),
            ):
                result = process_receipt(text_path)

        self.assertEqual(
            result["error"],
            "GEMINI rejected the request (HTTP 400).",
        )
        self.assertEqual(result["http_status"], 502)

    async def test_upload_saves_extracted_amount_and_transaction(self):
        inserted_id = ObjectId()
        current_user = {"_id": ObjectId()}
        expense_data = {
            "title": "Sample Store purchase",
            "category": "Food",
            "amount": 660.8,
            "description": "Receipt total including taxes",
        }
        created_expense = {
            "_id": inserted_id,
            **expense_data,
            "user_id": str(current_user["_id"]),
            "created_at": datetime.now(timezone.utc),
        }
        expense_collection = MagicMock()
        expense_collection.find_one.return_value = created_expense

        with (
            patch.object(
                expense_routes,
                "process_receipt",
                return_value={"expenses": expense_data},
            ),
            patch.object(expense_routes, "insert_expense", return_value=inserted_id) as insert_expense,
            patch.object(expense_routes, "get_collection_expense", return_value=expense_collection),
            patch.object(expense_routes, "insert_transaction", return_value=True) as insert_transaction,
            patch.object(expense_routes, "capture_monthly_spend", return_value=0.0) as capture,
            patch.object(expense_routes, "evaluate_budget_thresholds") as evaluate,
        ):
            result = await expense_routes.create_expense_from_file(
                UploadFile(filename="receipt.png", file=BytesIO(b"test image")),
                current_user=current_user,
            )

        self.assertEqual(result["expense"].amount, 660.8)
        insert_expense.assert_called_once()
        self.assertEqual(insert_expense.call_args.args[0]["amount"], 660.8)
        self.assertEqual(insert_transaction.call_args.args[0]["amount"], 660.8)
        self.assertFalse(insert_transaction.call_args.kwargs["update_total_spent"])
        captured_period = capture.call_args.args[1]
        self.assertIsInstance(captured_period, datetime)
        evaluate.assert_called_once_with(str(current_user["_id"]), captured_period, 0.0)

    async def test_upload_rejects_invalid_amount_without_saving(self):
        with (
            patch.object(
                expense_routes,
                "process_receipt",
                return_value={
                    "expenses": {
                        "title": "Sample Store purchase",
                        "category": "Food",
                        "amount": 0,
                        "description": "Receipt total",
                    }
                },
            ),
            patch.object(expense_routes, "insert_expense") as insert_expense,
        ):
            with self.assertRaises(HTTPException) as raised:
                await expense_routes.create_expense_from_file(
                    UploadFile(filename="receipt.png", file=BytesIO(b"test image")),
                    current_user={"_id": ObjectId()},
                )

        self.assertEqual(raised.exception.status_code, 400)
        insert_expense.assert_not_called()

    async def test_upload_returns_structured_error_for_provider_failure(self):
        with patch.object(
            expense_routes,
            "process_receipt",
            return_value={
                "error": "GEMINI rejected the request (HTTP 400).",
                "http_status": 502,
            },
        ):
            with self.assertRaises(HTTPException) as raised:
                await expense_routes.create_expense_from_file(
                    UploadFile(filename="receipt.png", file=BytesIO(b"test image")),
                    current_user={"_id": ObjectId()},
                )

        self.assertEqual(raised.exception.status_code, 502)
        self.assertEqual(
            raised.exception.detail,
            "Failed to process receipt: GEMINI rejected the request (HTTP 400).",
        )


if __name__ == "__main__":
    unittest.main()
