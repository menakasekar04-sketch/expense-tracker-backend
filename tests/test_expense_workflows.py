import unittest
from datetime import date, datetime, time, timedelta
from io import BytesIO
from unittest.mock import AsyncMock, MagicMock, patch

from bson import ObjectId
from fastapi import HTTPException, UploadFile

import routes.expense_transactions as expense_routes


class ExtendedExpenseTests(unittest.IsolatedAsyncioTestCase):
    async def test_create_persists_normalized_optional_metadata(self):
        expense_id = ObjectId()
        user_id = ObjectId()
        created = {
            "_id": expense_id,
            "title": "Coffee",
            "category": "Food",
            "amount": 80.0,
            "description": "Coffee",
            "created_at": datetime.utcnow(),
            "user_id": str(user_id),
            "merchant": "Cafe",
            "payment_method": "UPI",
            "tags": ["work"],
            "notes": "Morning stop",
        }
        collection = MagicMock()
        collection.find_one.return_value = created
        expense_input = expense_routes.ExpenseCreate(
            title=" Coffee ",
            category=" Food ",
            amount=80,
            description=" Coffee ",
            merchant=" Cafe ",
            payment_method=" UPI ",
            tags=[" work ", "work", ""],
            notes=" Morning stop ",
        )

        with (
            patch.object(expense_routes, "insert_expense", return_value=expense_id) as insert_expense,
            patch.object(expense_routes, "get_collection_expense", return_value=collection),
            patch.object(expense_routes, "insert_transaction", return_value=True),
            patch.object(expense_routes, "capture_monthly_spend", return_value=0.0) as capture,
            patch.object(expense_routes, "evaluate_budget_thresholds") as evaluate,
        ):
            response = await expense_routes.create_expense(
                expense_input,
                current_user={"_id": user_id},
            )

        saved_document = insert_expense.call_args.args[0]
        self.assertEqual(saved_document["title"], "Coffee")
        self.assertEqual(saved_document["merchant"], "Cafe")
        self.assertEqual(saved_document["payment_method"], "UPI")
        self.assertEqual(saved_document["tags"], ["work"])
        self.assertEqual(saved_document["notes"], "Morning stop")
        self.assertEqual(response.tags, ["work"])
        capture.assert_called_once_with(str(user_id), saved_document["created_at"])
        evaluate.assert_called_once_with(str(user_id), saved_document["created_at"], 0.0)

    async def test_receipt_preview_returns_draft_without_creating_expense(self):
        draft = {
            "title": "Grocery shop",
            "category": "Food",
            "amount": 340.0,
            "description": "Receipt total",
            "merchant": "Market",
            "payment_method": None,
            "tags": [],
            "notes": None,
        }
        with (
            patch.object(expense_routes, "_process_receipt_file", new=AsyncMock(return_value=(draft, b"receipt"))),
            patch.object(expense_routes, "insert_expense") as insert_expense,
        ):
            result = await expense_routes.preview_expense_receipt(
                UploadFile(filename="receipt.png", file=BytesIO(b"receipt")),
                current_user={"_id": ObjectId()},
            )

        self.assertEqual(result, draft)
        insert_expense.assert_not_called()

    async def test_confirmed_receipt_is_stored_and_linked_to_owned_expense(self):
        expense_id = ObjectId()
        receipt_id = ObjectId()
        user_id = ObjectId()
        created = {
            "_id": expense_id,
            "title": "Market",
            "category": "Food",
            "amount": 340.0,
            "description": "Groceries",
            "created_at": datetime.utcnow(),
            "user_id": str(user_id),
            "merchant": "Market",
            "payment_method": "UPI",
            "tags": ["home"],
            "notes": "weekly",
            "receipt_id": str(receipt_id),
        }
        database = MagicMock()
        collection = MagicMock()
        collection.update_one.return_value.matched_count = 1
        collection.find_one.return_value = created
        bucket = MagicMock()
        bucket.upload_from_stream.return_value = receipt_id

        with (
            patch.object(expense_routes, "get_db", return_value=database),
            patch.object(expense_routes, "GridFSBucket", return_value=bucket),
            patch.object(expense_routes, "insert_expense", return_value=expense_id) as insert_expense,
            patch.object(expense_routes, "get_collection_expense", return_value=collection),
            patch.object(expense_routes, "insert_transaction", return_value=True) as insert_transaction,
            patch.object(expense_routes, "capture_monthly_spend", return_value=0.0) as capture,
            patch.object(expense_routes, "evaluate_budget_thresholds") as evaluate,
        ):
            response = await expense_routes.confirm_expense_receipt(
                UploadFile(filename="market.png", file=BytesIO(b"image-data")),
                title="Market",
                category="Food",
                amount=340,
                description="Groceries",
                merchant="Market",
                payment_method="UPI",
                tags="home",
                notes="weekly",
                current_user={"_id": user_id},
            )

        self.assertEqual(response.receipt_id, str(receipt_id))
        self.assertEqual(insert_expense.call_args.args[0]["tags"], ["home"])
        bucket.upload_from_stream.assert_called_once()
        self.assertEqual(
            bucket.upload_from_stream.call_args.kwargs["metadata"],
            {"user_id": str(user_id), "expense_id": str(expense_id)},
        )
        collection.update_one.assert_called_once_with(
            {"_id": expense_id, "user_id": str(user_id)},
            {"$set": {"receipt_id": str(receipt_id)}},
        )
        self.assertFalse(insert_transaction.call_args.kwargs["update_total_spent"])
        captured_period = capture.call_args.args[1]
        self.assertIsInstance(captured_period, datetime)
        capture.assert_called_once_with(str(user_id), captured_period)
        evaluate.assert_called_once_with(str(user_id), captured_period, 0.0)

    async def test_receipt_download_does_not_lookup_gridfs_for_unowned_expense(self):
        collection = MagicMock()
        collection.find_one.return_value = None
        with (
            patch.object(expense_routes, "get_collection_expense", return_value=collection),
            patch.object(expense_routes, "get_db", return_value=MagicMock()),
            patch.object(expense_routes, "GridFSBucket") as bucket,
        ):
            with self.assertRaises(HTTPException) as raised:
                await expense_routes.download_expense_receipt(
                    str(ObjectId()),
                    current_user={"_id": ObjectId()},
                )

        self.assertEqual(raised.exception.status_code, 404)
        bucket.assert_not_called()


class RecurringExpenseTests(unittest.IsolatedAsyncioTestCase):
    async def test_monthly_schedule_preserves_anchor_day_across_short_months(self):
        self.assertEqual(
            expense_routes.advance_recurring_date(date(2026, 1, 31), "monthly", 31),
            date(2026, 2, 28),
        )
        self.assertEqual(
            expense_routes.advance_recurring_date(date(2026, 2, 28), "monthly", 31),
            date(2026, 3, 31),
        )

    async def test_template_creation_stores_next_due_date_without_creating_expense(self):
        user_id = ObjectId()
        template_id = ObjectId()
        templates = MagicMock()
        templates.insert_one.return_value.inserted_id = template_id
        database = MagicMock()
        database.__getitem__.return_value = templates
        template_input = expense_routes.RecurringTemplateCreate(
            title=" Rent ",
            category=" Home ",
            amount=12000,
            description=" Monthly rent ",
            frequency="monthly",
            start_date=date(2020, 1, 31),
        )

        with (
            patch.object(expense_routes, "get_db", return_value=database),
            patch.object(expense_routes, "insert_expense") as insert_expense,
        ):
            response = await expense_routes.create_recurring_template(
                template_input,
                current_user={"_id": user_id},
            )

        self.assertEqual(response.id, str(template_id))
        self.assertEqual(response.next_due_date, date(2020, 1, 31))
        self.assertEqual(templates.insert_one.call_args.args[0]["anchor_day"], 31)
        insert_expense.assert_not_called()

    async def test_confirm_creates_one_due_entry_then_advances_schedule(self):
        user_id = ObjectId()
        template_id = ObjectId()
        due_date = date.today()
        expense_id = ObjectId()
        template = {
            "_id": template_id,
            "user_id": str(user_id),
            "title": "Rent",
            "category": "Home",
            "amount": 12000.0,
            "description": "Monthly rent",
            "frequency": "monthly",
            "start_date": "2020-01-31",
            "next_due_date": due_date.isoformat(),
            "anchor_day": 31,
            "created_at": datetime.utcnow(),
        }
        created_expense = {
            "_id": expense_id,
            "user_id": str(user_id),
            "title": "Rent",
            "category": "Home",
            "amount": 12000.0,
            "description": "Monthly rent",
            "created_at": datetime.combine(due_date, time.min),
            "recurring_template_id": str(template_id),
        }
        templates = MagicMock()
        templates.find_one.return_value = template
        templates.update_one.return_value.matched_count = 1
        database = MagicMock()
        database.__getitem__.return_value = templates
        expenses = MagicMock()
        expenses.find_one.return_value = created_expense

        with (
            patch.object(expense_routes, "get_db", return_value=database),
            patch.object(expense_routes, "insert_expense", return_value=expense_id) as insert_expense,
            patch.object(expense_routes, "insert_transaction", return_value=True),
            patch.object(expense_routes, "get_collection_expense", return_value=expenses),
            patch.object(expense_routes, "capture_monthly_spend", return_value=0.0) as capture,
            patch.object(expense_routes, "evaluate_budget_thresholds") as evaluate,
        ):
            result = await expense_routes.confirm_recurring_expense(
                str(template_id),
                current_user={"_id": user_id},
            )

        self.assertEqual(result.recurring_template_id, str(template_id))
        self.assertEqual(insert_expense.call_args.args[0]["created_at"], datetime.combine(due_date, time.min))
        expected_next = expense_routes.advance_recurring_date(due_date, "monthly", 31)
        self.assertEqual(
            templates.update_one.call_args.args[1],
            {"$set": {"next_due_date": expected_next.isoformat()}},
        )
        self.assertEqual(
            capture.call_args.args,
            (str(user_id), datetime.combine(due_date, time.min)),
        )
        evaluate.assert_called_once_with(
            str(user_id),
            datetime.combine(due_date, time.min),
            0.0,
        )

    async def test_future_recurring_entry_cannot_be_confirmed(self):
        user_id = ObjectId()
        template_id = ObjectId()
        template = {
            "_id": template_id,
            "user_id": str(user_id),
            "next_due_date": (date.today() + timedelta(days=1)).isoformat(),
        }
        templates = MagicMock()
        templates.find_one.return_value = template
        database = MagicMock()
        database.__getitem__.return_value = templates

        with (
            patch.object(expense_routes, "get_db", return_value=database),
            patch.object(expense_routes, "insert_expense") as insert_expense,
        ):
            with self.assertRaises(HTTPException) as raised:
                await expense_routes.confirm_recurring_expense(
                    str(template_id),
                    current_user={"_id": user_id},
                )

        self.assertEqual(raised.exception.status_code, 409)
        insert_expense.assert_not_called()
