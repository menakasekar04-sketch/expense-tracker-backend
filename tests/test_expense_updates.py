import unittest
from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from bson import ObjectId
from fastapi import HTTPException

import routes.expense_transactions as expense_routes


class ExpenseUpdateTests(unittest.IsolatedAsyncioTestCase):
    async def test_update_changes_expense_transaction_and_user_total(self):
        expense_id = ObjectId()
        user_id = ObjectId()
        existing = {
            "_id": expense_id,
            "title": "Lunch",
            "category": "Food",
            "amount": 100.0,
            "description": "Meal",
            "created_at": expense_routes.datetime.utcnow(),
            "user_id": str(user_id),
        }
        updated = {**existing, "amount": 150.0, "category": "Dining"}
        expense_collection = MagicMock()
        expense_collection.find_one.side_effect = [existing, updated]
        expense_collection.update_one.return_value = SimpleNamespace(matched_count=1)
        transaction_collection = MagicMock()
        user_collection = MagicMock()

        with (
            patch.object(expense_routes, "get_collection_expense", return_value=expense_collection),
            patch.object(expense_routes, "get_collection_transactions", return_value=transaction_collection),
            patch.object(expense_routes, "get_collection_users", return_value=user_collection),
        ):
            response = await expense_routes.update_user_expense(
                str(expense_id),
                expense_routes.ExpenseUpdate(amount=150, category="Dining"),
                current_user={"_id": user_id},
            )

        self.assertEqual(response.amount, 150.0)
        self.assertEqual(response.category, "Dining")
        transaction_collection.update_many.assert_called_once_with(
            {"user_id": str(user_id), "expense_id": str(expense_id)},
            {"$set": {"category": "Dining", "amount": 150.0, "description": "Meal"}},
        )
        user_collection.update_one.assert_called_once_with(
            {"_id": user_id}, {"$inc": {"total_spent": 50.0}}
        )

    async def test_update_does_not_allow_access_to_another_users_expense(self):
        expense_id = ObjectId()
        expense_collection = MagicMock()
        expense_collection.find_one.return_value = None

        with patch.object(expense_routes, "get_collection_expense", return_value=expense_collection):
            with self.assertRaises(HTTPException) as raised:
                await expense_routes.update_user_expense(
                    str(expense_id),
                    expense_routes.ExpenseUpdate(title="Changed"),
                    current_user={"_id": ObjectId()},
                )

        self.assertEqual(raised.exception.status_code, 404)
        expense_collection.update_one.assert_not_called()

    async def test_date_move_rechecks_both_utc_months(self):
        expense_id = ObjectId()
        user_id = ObjectId()
        old_date = datetime(2026, 12, 31, 23, 0)
        new_date = datetime(2027, 1, 1, 0, 0)
        existing = {
            "_id": expense_id,
            "title": "Travel",
            "category": "Transit",
            "amount": 75.0,
            "description": "Fare",
            "created_at": old_date,
            "user_id": str(user_id),
        }
        updated = {**existing, "created_at": new_date}
        expense_collection = MagicMock()
        expense_collection.find_one.side_effect = [existing, updated]
        expense_collection.update_one.return_value = SimpleNamespace(matched_count=1)

        with (
            patch.object(expense_routes, "get_collection_expense", return_value=expense_collection),
            patch.object(expense_routes, "get_collection_transactions", return_value=None),
            patch.object(expense_routes, "capture_monthly_spend", side_effect=[100.0, 0.0]) as capture,
            patch.object(expense_routes, "evaluate_budget_thresholds") as evaluate,
        ):
            result = await expense_routes.update_user_expense(
                str(expense_id),
                expense_routes.ExpenseUpdate(created_at=new_date),
                current_user={"_id": user_id},
            )

        self.assertEqual(result.created_at, new_date)
        self.assertEqual(capture.call_count, 2)
        self.assertEqual(evaluate.call_args_list[0].args, (str(user_id), old_date, 100.0))
        self.assertEqual(evaluate.call_args_list[1].args, (str(user_id), new_date, 0.0))

    async def test_delete_rechecks_spend_for_the_expense_month(self):
        expense_id = ObjectId()
        user_id = ObjectId()
        expense_date = datetime(2026, 12, 4)
        expense_collection = MagicMock()
        expense_collection.find_one.return_value = {
            "_id": expense_id,
            "created_at": expense_date,
            "user_id": str(user_id),
        }

        with (
            patch.object(expense_routes, "get_collection_expense", return_value=expense_collection),
            patch.object(expense_routes, "capture_monthly_spend", return_value=200.0) as capture,
            patch.object(expense_routes, "delete_expense", return_value=True),
            patch.object(expense_routes, "evaluate_budget_thresholds") as evaluate,
        ):
            await expense_routes.delete_user_expense(
                str(expense_id),
                current_user={"_id": user_id},
            )

        capture.assert_called_once_with(str(user_id), expense_date)
        evaluate.assert_called_once_with(str(user_id), expense_date, 200.0)


class ExpenseQueryTests(unittest.IsolatedAsyncioTestCase):
    async def test_list_accepts_legacy_dashboard_page_limit_of_500(self):
        collection = MagicMock()
        cursor = collection.find.return_value
        cursor.sort.return_value = cursor
        cursor.skip.return_value = cursor
        cursor.limit.return_value = cursor
        cursor.__iter__.return_value = iter([])

        with patch.object(expense_routes, "get_collection_expense", return_value=collection):
            result = await expense_routes.get_user_expenses(
                current_user={"_id": ObjectId()},
                limit=500,
                skip=0,
                search=None,
                category=None,
                payment_method=None,
                tag=None,
                start_date=None,
                end_date=None,
                merchant=None,
                sort_by="newest",
            )

        self.assertEqual(result, [])
        cursor.limit.assert_called_once_with(500)

    async def test_list_applies_owner_filters_sort_and_pagination(self):
        user_id = ObjectId()
        collection = MagicMock()
        cursor = collection.find.return_value
        cursor.sort.return_value = cursor
        cursor.skip.return_value = cursor
        cursor.limit.return_value = cursor
        cursor.__iter__.return_value = iter([])
        start_date = date(2026, 12, 1)
        end_date = date(2026, 12, 27)

        with patch.object(expense_routes, "get_collection_expense", return_value=collection):
            result = await expense_routes.get_user_expenses(
                current_user={"_id": user_id},
                limit=10,
                skip=20,
                search="tea+coffee",
                category="Food",
                payment_method=None,
                tag=None,
                start_date=start_date,
                end_date=end_date,
                merchant=None,
                sort_by="amount_asc",
            )

        self.assertEqual(result, [])
        collection.find.assert_called_once_with({
            "user_id": str(user_id),
            "$or": [
                {"title": {"$regex": r"tea\+coffee", "$options": "i"}},
                {"description": {"$regex": r"tea\+coffee", "$options": "i"}},
                {"category": {"$regex": r"tea\+coffee", "$options": "i"}},
                {"merchant": {"$regex": r"tea\+coffee", "$options": "i"}},
                {"payment_method": {"$regex": r"tea\+coffee", "$options": "i"}},
                {"tags": {"$regex": r"tea\+coffee", "$options": "i"}},
                {"notes": {"$regex": r"tea\+coffee", "$options": "i"}},
            ],
            "category": "Food",
            "created_at": {
                "$gte": datetime(2026, 12, 1),
                "$lt": datetime(2026, 12, 28),
            },
        })
        cursor.sort.assert_called_once_with([
            ("amount", 1), ("created_at", -1), ("_id", -1)
        ])
        cursor.skip.assert_called_once_with(20)
        cursor.limit.assert_called_once_with(10)

    async def test_filtered_summary_aggregates_all_matching_records(self):
        user_id = ObjectId()
        collection = MagicMock()
        collection.aggregate.return_value = [
            {"total_amount": 800.5, "expense_count": 4}
        ]

        with patch.object(expense_routes, "get_collection_expense", return_value=collection):
            result = await expense_routes.get_filtered_expense_summary(
                current_user={"_id": user_id},
                search=None,
                category="Food",
                payment_method=None,
                tag=None,
                start_date=None,
                end_date=None,
                merchant=None,
            )

        self.assertEqual(result.total_amount, 800.5)
        self.assertEqual(result.expense_count, 4)
        collection.aggregate.assert_called_once_with([
            {"$match": {"user_id": str(user_id), "category": "Food"}},
            {"$group": {
                "_id": None,
                "total_amount": {"$sum": "$amount"},
                "expense_count": {"$sum": 1},
            }},
        ])

    async def test_invalid_date_range_is_rejected(self):
        with self.assertRaises(HTTPException) as raised:
            expense_routes.build_expense_filter(
                "user-1",
                start_date=date(2026, 12, 27),
                end_date=date(2026, 12, 1),
            )

        self.assertEqual(raised.exception.status_code, 422)
