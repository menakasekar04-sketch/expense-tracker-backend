import unittest
from datetime import date, datetime
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from bson import ObjectId
from fastapi import HTTPException, UploadFile

import routes.expense_transactions as expense_routes


class ExpensePhaseFourTests(unittest.IsolatedAsyncioTestCase):
    async def test_bulk_update_scopes_by_owner_and_reports_missing_ids(self):
        user_id = ObjectId()
        expense_id = ObjectId()
        owned_expense = {
            "_id": expense_id,
            "title": "Lunch",
            "category": "Food",
            "amount": 100.0,
            "description": "Meal",
            "created_at": datetime(2026, 12, 1),
            "user_id": str(user_id),
            "tags": ["home"],
        }
        collection = MagicMock()
        collection.find_one.side_effect = [owned_expense, None]
        collection.update_one.return_value = SimpleNamespace(matched_count=1)
        transactions = MagicMock()

        with (
            patch.object(expense_routes, "get_collection_expense", return_value=collection),
            patch.object(expense_routes, "get_collection_transactions", return_value=transactions),
        ):
            result = await expense_routes.bulk_update_expenses(
                expense_routes.BulkExpenseUpdateRequest(
                    ids=[str(expense_id), "not-owned"],
                    category=" Travel ",
                    add_tags=["work"],
                ),
                current_user={"_id": user_id},
            )

        self.assertEqual(result.succeeded_ids, [str(expense_id)])
        self.assertEqual(result.failed_ids, ["not-owned"])
        collection.update_one.assert_called_once_with(
            {"_id": expense_id, "user_id": str(user_id)},
            {"$set": {"category": "Travel", "tags": ["home", "work"]}},
        )
        transactions.update_many.assert_called_once_with(
            {"user_id": str(user_id), "expense_id": str(expense_id)},
            {"$set": {"category": "Travel"}},
        )

    async def test_bulk_delete_reports_per_expense_failures(self):
        user_id = ObjectId()
        with patch.object(
            expense_routes,
            "delete_user_expense",
            new=AsyncMock(side_effect=[None, HTTPException(status_code=404)]),
        ) as delete_expense:
            result = await expense_routes.bulk_delete_expenses(
                expense_routes.BulkExpenseDeleteRequest(ids=["owned", "missing"]),
                current_user={"_id": user_id},
            )

        self.assertEqual(result.succeeded_ids, ["owned"])
        self.assertEqual(result.failed_ids, ["missing"])
        self.assertEqual(delete_expense.await_count, 2)

    async def test_csv_preview_flags_duplicates_and_invalid_rows_without_writing(self):
        existing = {
            "_id": ObjectId(),
            "title": "Bus fare",
            "category": "Travel",
            "amount": 50.0,
            "description": "Trip",
            "created_at": datetime(2026, 12, 27),
            "user_id": "user-1",
        }
        collection = MagicMock()
        csv_data = (
            "title,category,amount,description,date\n"
            "Bus fare,Travel,50,Trip,2026-12-27\n"
            ",Travel,20,Trip,2026-12-27\n"
        ).encode()
        upload = UploadFile(filename="expenses.csv", file=BytesIO(csv_data))

        with (
            patch.object(expense_routes, "get_collection_expense", return_value=collection),
            patch.object(expense_routes, "find_potential_duplicates", return_value=[existing]),
            patch.object(expense_routes, "insert_expense") as insert_expense,
        ):
            result = await expense_routes.preview_expenses_csv(
                upload,
                current_user={"_id": "user-1"},
            )

        self.assertEqual(result["valid_count"], 1)
        self.assertEqual(result["invalid_count"], 1)
        self.assertEqual(result["duplicate_count"], 1)
        self.assertTrue(result["rows"][0]["possible_duplicate"])
        self.assertIn("Title is required", result["rows"][1]["errors"])
        insert_expense.assert_not_called()

    async def test_csv_import_skips_duplicates_and_persists_valid_rows(self):
        user_id = ObjectId()
        duplicate = {
            "_id": ObjectId(),
            "title": "Bus fare",
            "category": "Travel",
            "amount": 50.0,
            "description": "Trip",
            "created_at": datetime(2026, 12, 27),
            "user_id": str(user_id),
        }
        collection = MagicMock()
        records = [
            expense_routes.ExpenseImportRecord(
                title="Bus fare",
                category="Travel",
                amount=50,
                description="Trip",
                date=date(2026, 12, 27),
            ),
            expense_routes.ExpenseImportRecord(
                title="Tea",
                category="Food",
                amount=20,
                description="Evening tea",
                date=date(2026, 12, 27),
                tags=["home"],
            ),
        ]

        with (
            patch.object(expense_routes, "get_collection_expense", return_value=collection),
            patch.object(expense_routes, "find_potential_duplicates", side_effect=[[duplicate], []]),
            patch.object(expense_routes, "insert_expense", return_value=ObjectId()) as insert_expense,
            patch.object(expense_routes, "insert_transaction", return_value=True) as insert_transaction,
            patch.object(expense_routes, "capture_monthly_spend", return_value=0.0) as capture,
            patch.object(expense_routes, "evaluate_budget_thresholds") as evaluate,
        ):
            result = await expense_routes.confirm_expenses_csv_import(
                expense_routes.ExpenseImportConfirm(rows=records, include_duplicates=False),
                current_user={"_id": user_id},
            )

        self.assertEqual(result.imported_count, 1)
        self.assertEqual(result.skipped_duplicates, 1)
        self.assertEqual(result.failed_count, 0)
        self.assertEqual(insert_expense.call_count, 1)
        self.assertEqual(insert_transaction.call_args.kwargs, {"update_total_spent": False})
        self.assertEqual(insert_transaction.call_args.args[0]["user_id"], str(user_id))
        capture.assert_called_once_with(str(user_id), datetime(2026, 12, 27))
        evaluate.assert_called_once_with(str(user_id), datetime(2026, 12, 27), 0.0)

    async def test_csv_export_is_user_scoped_and_neutralizes_spreadsheet_formulas(self):
        user_id = ObjectId()
        collection = MagicMock()
        cursor = collection.find.return_value
        cursor.sort.return_value = cursor
        cursor.__iter__.return_value = iter([{
            "_id": ObjectId(),
            "title": "=SUM(A1:A2)",
            "category": "Food",
            "amount": 10.0,
            "description": "Formula test",
            "created_at": datetime(2026, 12, 27),
            "user_id": str(user_id),
            "tags": [],
        }])

        with patch.object(expense_routes, "get_collection_expense", return_value=collection):
            response = await expense_routes.export_expenses_csv(
                current_user={"_id": user_id},
                ids=None,
                search=None,
                category=None,
                payment_method=None,
                tag=None,
                start_date=None,
                end_date=None,
                merchant=None,
            )

        collection.find.assert_called_once_with({"user_id": str(user_id)})
        self.assertIn("'=SUM(A1:A2)", response.body.decode())


if __name__ == "__main__":
    unittest.main()
