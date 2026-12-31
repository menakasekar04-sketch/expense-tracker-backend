import unittest
from datetime import date, datetime, timedelta
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from bson import ObjectId
from fastapi import HTTPException

import routes.analytics as analytics_routes
from services.ai_provider import AIProviderTimeout


class AnalyticsOverviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_daily_grouping_applies_escaped_expense_filters_consistently(self):
        user_id = ObjectId()
        collection = MagicMock()
        collection.aggregate.side_effect = [
            [{"total_spend": 20.0, "transaction_count": 1, "average_transaction": 20.0}],
            [{"top": [], "totals": []}],
            [{"top": [], "totals": []}],
            [{"top": [], "totals": []}],
            [{"top": [], "totals": []}],
            [],
            [],
            [],
            [],
            [],
        ]
        with patch.object(analytics_routes, "get_collection_expense", return_value=collection):
            result = await analytics_routes.get_analytics_overview(
                start_date=date(2026, 12, 1),
                end_date=date(2026, 12, 1),
                interval="daily",
                category="Food (Cafe)",
                merchant="Coffee+",
                payment_method="UPI",
                tag="work",
                include_comparison=False,
                current_user={"_id": user_id, "budget": 0},
            )

        query = collection.aggregate.call_args_list[0].args[0][0]["$match"]
        self.assertEqual(query["category"], {"$regex": r"^Food\ \(Cafe\)$", "$options": "i"})
        self.assertEqual(query["merchant"], {"$regex": r"^Coffee\+$", "$options": "i"})
        self.assertEqual(query["payment_method"], {"$regex": "^UPI$", "$options": "i"})
        self.assertEqual(query["tags"], {"$regex": "^work$", "$options": "i"})
        self.assertEqual(result.interval, "daily")
        self.assertEqual(result.series[0].period, "2026-12-01")
        self.assertIsNone(result.comparison)

    async def test_overview_uses_user_scoped_inclusive_calendar_range_and_comparison(self):
        user_id = ObjectId()
        collection = MagicMock()
        collection.aggregate.side_effect = [
            [{"total_spend": 100.0, "transaction_count": 2, "average_transaction": 50.0}],
            [{"total_spend": 40.0, "transaction_count": 1, "average_transaction": 40.0}],
            [{"top": [
                {"_id": "Food", "total_spend": 60.0, "transaction_count": 1},
                {"_id": "Travel", "total_spend": 40.0, "transaction_count": 1},
            ], "totals": [{"total_spend": 100.0, "transaction_count": 2, "group_count": 2}]}],
            [{"top": [], "totals": []}],
            [{"top": [], "totals": []}],
            [{"top": [], "totals": []}],
            [{"_id": {"year": 2026, "month": 12}, "total_spend": 100.0, "transaction_count": 2}],
            [{"_id": 2, "total_spend": 70.0, "transaction_count": 1}],
            [],
            [],
            [],
            [],
            [],
            [],
        ]

        with patch.object(analytics_routes, "get_collection_expense", return_value=collection):
            result = await analytics_routes.get_analytics_overview(
                start_date=date(2026, 12, 1),
                end_date=date(2026, 12, 31),
                interval="monthly",
                category=None,
                merchant=None,
                payment_method=None,
                tag=None,
                include_comparison=True,
                current_user={"_id": user_id, "budget": 1000},
            )

        period_match = collection.aggregate.call_args_list[0].args[0][0]["$match"]
        self.assertEqual(period_match, {
            "user_id": str(user_id),
            "created_at": {
                "$gte": datetime(2026, 12, 1),
                "$lt": datetime(2027, 1, 1),
            },
        })
        self.assertEqual(result.total_spend, 100.0)
        self.assertEqual(result.average_transaction, 50.0)
        self.assertEqual(result.budget_target, 1000.0)
        self.assertEqual(result.budget_utilization_percentage, 10.0)
        self.assertEqual(result.largest_category.name, "Food")
        self.assertEqual(result.series[0].period, "2026-12")
        self.assertEqual(result.comparison.spend_change, 60.0)
        self.assertAlmostEqual(result.comparison.spend_change_percentage, 150.0)
        self.assertEqual(result.interval, "monthly")
        self.assertEqual(result.weekdays[0].weekday, "Monday")
        self.assertEqual(result.weekdays[0].total_spend, 70.0)
        self.assertEqual(result.recurring_activity.confirmed_expense_count, 0)

    async def test_overview_prorates_budget_and_handles_zero_baseline_percentages(self):
        collection = MagicMock()
        collection.aggregate.side_effect = [
            [{"total_spend": 0.0, "transaction_count": 0, "average_transaction": 0.0}],
            [],
            [{"top": [], "totals": []}],
            [{"top": [], "totals": []}],
            [{"top": [], "totals": []}],
            [{"top": [], "totals": []}],
            [],
            [],
            [],
            [],
        ]
        with patch.object(analytics_routes, "get_collection_expense", return_value=collection):
            result = await analytics_routes.get_analytics_overview(
                start_date=date(2024, 2, 10),
                end_date=date(2024, 2, 19),
                interval="monthly",
                category=None,
                merchant=None,
                payment_method=None,
                tag=None,
                include_comparison=True,
                current_user={"_id": ObjectId(), "budget": 2900},
            )

        self.assertEqual(result.budget_target, 1000.0)
        self.assertEqual(result.budget_utilization_percentage, 0.0)
        self.assertIsNone(result.comparison.spend_change_percentage)
        self.assertIsNone(result.comparison.transaction_count_change_percentage)
        self.assertEqual(len(result.series), 1)
        self.assertEqual(result.series[0].total_spend, 0.0)
        self.assertIsNone(result.largest_category)

    async def test_budget_pacing_prorates_expected_spend_and_projects_month_end(self):
        collection = MagicMock()
        collection.aggregate.return_value = [{"actual_to_date": 580.0}]

        pacing = analytics_routes._build_budget_pacing(
            collection,
            "user-1",
            2900,
            date(2024, 2, 15),
            {},
        )

        self.assertEqual(pacing.expected_by_today, 1500.0)
        self.assertEqual(pacing.actual_to_date, 580.0)
        self.assertAlmostEqual(pacing.projected_month_end, 580 / 15 * 29)
        match = collection.aggregate.call_args.args[0][0]["$match"]
        self.assertEqual(match["user_id"], "user-1")

    async def test_category_anomaly_requires_both_explainable_thresholds(self):
        previous = {"top": [
            {"_id": "Food", "total_spend": 300.0, "transaction_count": 1},
        ], "totals": [{
            "total_spend": 300.0,
            "transaction_count": 1,
            "group_count": 1,
        }]}
        collection = MagicMock()
        collection.aggregate.side_effect = [[previous]]
        comparison = analytics_routes.AnalyticsPeriodComparison(
            start_date=date(2026, 11, 1),
            end_date=date(2026, 11, 30),
            total_spend=300.0,
            transaction_count=1,
            average_transaction=300.0,
            spend_change=500.0,
            spend_change_percentage=166.7,
            transaction_count_change=1,
            transaction_count_change_percentage=100.0,
            average_transaction_change=500.0,
            average_transaction_change_percentage=166.7,
        )

        alerts = analytics_routes._build_category_anomalies(
            collection,
            "user-1",
            date(2026, 12, 1),
            date(2026, 12, 31),
            comparison,
            {},
            [analytics_routes.AnalyticsBreakdown(
                name="Food",
                total_spend=800.0,
                transaction_count=2,
                percentage_of_total=100.0,
            )],
        )

        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0].increase, 500.0)
        self.assertGreaterEqual(alerts[0].increase_percentage, 50)
        self.assertIn("INR 500", alerts[0].rule)

    async def test_transaction_outlier_compares_against_user_category_history(self):
        collection = MagicMock()
        collection.aggregate.return_value = [{"_id": "Food", "average_amount": 200.0}]
        cursor = MagicMock()
        cursor.sort.return_value = cursor
        cursor.limit.return_value = [
            {
                "title": "Dinner",
                "category": "Food",
                "amount": 1500.0,
                "created_at": datetime(2026, 12, 10),
            },
            {
                "title": "Snack",
                "category": "Food",
                "amount": 1100.0,
                "created_at": datetime(2026, 12, 11),
            },
        ]
        collection.find.return_value = cursor

        alerts, truncated = analytics_routes._build_expense_outliers(
            collection,
            "user-1",
            date(2026, 12, 1),
            date(2026, 12, 31),
            {},
        )

        self.assertFalse(truncated)
        self.assertEqual(len(alerts), 2)
        self.assertEqual(alerts[0].title, "Dinner")
        self.assertEqual(alerts[0].alert_threshold, 1000.0)
        self.assertIn("previous 90 days", alerts[0].rule)
        historical_match = collection.aggregate.call_args.args[0][0]["$match"]
        self.assertEqual(historical_match["user_id"], "user-1")

    async def test_forecast_requires_fourteen_active_days_and_uses_trailing_calendar_days(self):
        today = date(2026, 12, 27)
        collection = MagicMock()
        collection.aggregate.return_value = [
            {"_id": (today - timedelta(days=offset)).isoformat(), "total_spend": 100.0}
            for offset in range(14)
        ]

        forecast = analytics_routes._build_forecast(collection, "user-1", today, {})

        self.assertTrue(forecast.available)
        self.assertEqual(forecast.active_days, 14)
        self.assertEqual(forecast.forecast_days, 7)
        self.assertAlmostEqual(forecast.estimated_spend, 100 / 30 * 14 * 7)
        self.assertLessEqual(forecast.lower_estimate, forecast.estimated_spend)
        self.assertGreaterEqual(forecast.upper_estimate, forecast.estimated_spend)

        collection.aggregate.return_value = [
            {"_id": (today - timedelta(days=offset)).isoformat(), "total_spend": 100.0}
            for offset in range(13)
        ]
        insufficient = analytics_routes._build_forecast(collection, "user-1", today, {})
        self.assertFalse(insufficient.available)
        self.assertIn("14 days", insufficient.reason)

    async def test_preferences_are_persisted_per_user_with_iso_dates(self):
        user_id = ObjectId()
        collection = MagicMock()
        collection.update_one.return_value.matched_count = 1
        preferences = analytics_routes.AnalyticsPreferences(
            preset="custom",
            start_date=date(2026, 11, 1),
            end_date=date(2026, 11, 30),
            interval="weekly",
            include_comparison=False,
            visible_charts=["trend", "pacing"],
        )

        with patch.object(analytics_routes, "get_collection_users", return_value=collection):
            saved = await analytics_routes.save_analytics_preferences(
                preferences=preferences,
                current_user={"_id": user_id},
            )

        self.assertEqual(saved, preferences)
        query, update = collection.update_one.call_args.args
        self.assertEqual(query, {"_id": user_id})
        self.assertEqual(update["$set"]["analytics_preferences"]["start_date"], "2026-11-01")
        self.assertEqual(update["$set"]["analytics_preferences"]["visible_charts"], ["trend", "pacing"])

    async def test_csv_export_is_user_scoped_and_escapes_formula_cells(self):
        collection = MagicMock()
        cursor = MagicMock()
        cursor.sort.return_value = cursor
        cursor.limit.return_value = [{
            "created_at": datetime(2026, 12, 1),
            "title": "=SUM(1,1)",
            "amount": 100,
            "category": "Food",
            "merchant": "Cafe",
            "payment_method": "UPI",
            "tags": ["work"],
            "description": "Lunch",
            "notes": "",
        }]
        collection.find.return_value = cursor
        collection.count_documents.return_value = 1

        with patch.object(analytics_routes, "get_collection_expense", return_value=collection):
            response = await analytics_routes.export_analytics_csv(
                start_date=date(2026, 12, 1),
                end_date=date(2026, 12, 31),
                category=None,
                merchant=None,
                payment_method=None,
                tag=None,
                current_user={"_id": "user-1"},
            )
        chunks = []
        async for chunk in response.body_iterator:
            chunks.append(chunk.decode() if isinstance(chunk, bytes) else chunk)
        csv_text = "".join(chunks)

        self.assertIn("amount_inr", csv_text)
        self.assertIn("'=SUM(1,1)", csv_text)
        query = collection.find.call_args.args[0]
        self.assertEqual(query["user_id"], "user-1")

    async def test_ai_insights_require_an_explicitly_configured_provider(self):
        request = analytics_routes.AnalyticsInsightRequest(
            start_date=date(2026, 12, 1),
            end_date=date(2026, 12, 31),
        )
        with patch.dict(
            "services.ai_provider.os.environ",
            {"CURRENT_AI": "OPENAI", "OPENAI_API_KEY": ""},
        ):
            with self.assertRaises(HTTPException) as unavailable:
                await analytics_routes.get_ai_analytics_insights(
                    request=request,
                    current_user={"_id": ObjectId()},
                )

        self.assertEqual(unavailable.exception.status_code, 503)
        self.assertIn("non-AI analytics page remains available", unavailable.exception.detail)

    async def test_ai_insights_uses_openai_and_preserves_evidence_validation(self):
        request = analytics_routes.AnalyticsInsightRequest(
            start_date=date(2026, 12, 1),
            end_date=date(2026, 12, 31),
            question="How much did I spend?",
        )
        overview = SimpleNamespace(
            start_date=request.start_date,
            end_date=request.end_date,
            total_spend=1250.0,
            transaction_count=3,
            average_transaction=1250 / 3,
            budget_utilization_percentage=None,
            comparison=None,
            categories=[],
        )
        response_text = '{"claims":[{"text":"You spent INR 1,250.00.","evidence_ids":["period_spend"]}]}'
        with (
            patch.dict(
                "services.ai_provider.os.environ",
                {"CURRENT_AI": "OPENAI", "OPENAI_API_KEY": "test-key"},
            ),
            patch.object(
                analytics_routes,
                "get_analytics_overview",
                new=AsyncMock(return_value=overview),
            ),
            patch.object(analytics_routes, "generate_json", return_value=response_text) as generate,
        ):
            result = await analytics_routes.get_ai_analytics_insights(
                request=request,
                current_user={"_id": ObjectId()},
            )

        self.assertEqual(result.claims[0].text, "You spent INR 1,250.00.")
        self.assertEqual(result.claims[0].evidence[0].value, "INR 1,250.00")
        metric_line = generate.call_args.args[1].splitlines()[0]
        metrics = json.loads(metric_line.removeprefix("Selected-period metrics: "))
        self.assertEqual(metrics[0]["value"], "INR 1,250.00")
        self.assertEqual(generate.call_args.kwargs["timeout_seconds"], 15)

    async def test_ai_insights_maps_provider_timeout_to_gateway_timeout(self):
        request = analytics_routes.AnalyticsInsightRequest(
            start_date=date(2026, 12, 1),
            end_date=date(2026, 12, 31),
        )
        overview = SimpleNamespace(
            start_date=request.start_date,
            end_date=request.end_date,
            total_spend=0,
            transaction_count=0,
            average_transaction=0,
            budget_utilization_percentage=None,
            comparison=None,
            categories=[],
        )
        with (
            patch.dict(
                "services.ai_provider.os.environ",
                {"CURRENT_AI": "OPENAI", "OPENAI_API_KEY": "test-key"},
            ),
            patch.object(
                analytics_routes,
                "get_analytics_overview",
                new=AsyncMock(return_value=overview),
            ),
            patch.object(
                analytics_routes,
                "generate_json",
                side_effect=AIProviderTimeout("OpenAI request timed out."),
            ),
        ):
            with self.assertRaises(HTTPException) as raised:
                await analytics_routes.get_ai_analytics_insights(
                    request=request,
                    current_user={"_id": ObjectId()},
                )

        self.assertEqual(raised.exception.status_code, 504)
        self.assertIn("non-AI analytics remain available", raised.exception.detail)

    async def test_overview_rejects_reversed_or_oversized_ranges(self):
        with patch.object(analytics_routes, "get_collection_expense") as get_collection:
            with self.assertRaises(HTTPException) as reversed_range:
                await analytics_routes.get_analytics_overview(
                    start_date=date(2026, 12, 2),
                    end_date=date(2026, 12, 1),
                    current_user={"_id": ObjectId()},
                )
            with self.assertRaises(HTTPException) as oversized_range:
                await analytics_routes.get_analytics_overview(
                    start_date=date(2020, 1, 1),
                    end_date=date(2026, 12, 31),
                    current_user={"_id": ObjectId()},
                )

        self.assertEqual(reversed_range.exception.status_code, 422)
        self.assertEqual(oversized_range.exception.status_code, 422)
        get_collection.assert_not_called()


if __name__ == "__main__":
    unittest.main()
