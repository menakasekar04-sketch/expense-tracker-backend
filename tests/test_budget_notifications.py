import smtplib
import unittest
from datetime import date, datetime, timedelta
from unittest.mock import MagicMock, patch

from pymongo.errors import DuplicateKeyError

from services import budget_notifications
from services.email_sender import send_budget_alert


class BudgetNotificationTests(unittest.TestCase):
    def test_month_bounds_use_utc_calendar_month(self):
        self.assertEqual(
            budget_notifications.month_bounds(datetime(2026, 12, 31, 23, 30)),
            (datetime(2026, 12, 1), datetime(2027, 1, 1)),
        )
        self.assertEqual(
            budget_notifications.month_bounds(date(2027, 1, 1)),
            (datetime(2027, 1, 1), datetime(2027, 2, 1)),
        )

    @patch.dict("os.environ", {"BUDGET_EMAIL_ALERTS_ENABLED": "true"})
    def test_enqueue_only_thresholds_crossed_and_replays_are_idempotent(self):
        user_id = "507f1f77bcf86cd799439011"
        user_collection = MagicMock()
        user_collection.find_one.return_value = {
            "_id": None,
            "email": "verified@example.test",
            "email_verified": True,
            "budget_email_enabled": True,
            "budget": 100.0,
        }
        expenses = MagicMock()
        expenses.aggregate.return_value = [{"total": 80.0}]
        outbox = MagicMock()
        outbox.insert_one.side_effect = [
            None,
            None,
            DuplicateKeyError("duplicate"),
            DuplicateKeyError("duplicate"),
        ]
        database = MagicMock()
        database.__getitem__.return_value = outbox

        with (
            patch.object(budget_notifications, "get_collection_users", return_value=user_collection),
            patch.object(budget_notifications, "get_collection_expense", return_value=expenses),
            patch.object(budget_notifications, "get_db", return_value=database),
        ):
            for _ in range(2):
                budget_notifications.evaluate_budget_thresholds(
                    user_id,
                    date(2026, 4, 17),
                    previous_spend=40.0,
                )

        self.assertEqual(outbox.insert_one.call_count, 4)
        first_keys = {
            call.args[0]["idempotency_key"]
            for call in outbox.insert_one.call_args_list[:2]
        }
        self.assertEqual(
            first_keys,
            {f"{user_id}:2026-04:50", f"{user_id}:2026-04:75"},
        )
        self.assertTrue(all(call.args[0]["recipient"] == "verified@example.test"
                            for call in outbox.insert_one.call_args_list[:2]))
        self.assertEqual(expenses.aggregate.call_count, 2)

    def test_delivery_failure_is_rescheduled_with_safe_error_summary(self):
        outbox = MagicMock()
        outbox.find_one_and_update.return_value = {
            "_id": "outbox-id",
            "idempotency_key": "user:2026-04:50",
            "recipient": "user@example.test",
            "threshold": 50,
            "period": "2026-04",
            "current_spend": 500.0,
            "budget": 1000.0,
            "attempts": 1,
        }
        database = MagicMock()
        database.__getitem__.return_value = outbox

        with patch("services.budget_notifications.send_budget_alert", side_effect=smtplib.SMTPException):
            self.assertTrue(budget_notifications.process_one_outbox_message(database))

        update = outbox.update_one.call_args.args[1]
        self.assertEqual(update["$set"]["status"], "pending")
        self.assertEqual(update["$set"]["last_error"], "SMTPException")
        self.assertEqual(
            update["$set"]["next_attempt_at"]
            - outbox.find_one_and_update.call_args.args[0]["next_attempt_at"]["$lte"],
            timedelta(seconds=30),
        )
        self.assertEqual(update["$unset"], {"lease_until": ""})

    def test_delivery_is_marked_permanently_failed_after_retry_limit(self):
        outbox = MagicMock()
        outbox.find_one_and_update.return_value = {
            "_id": "outbox-id",
            "recipient": "user@example.test",
            "threshold": 100,
            "period": "2026-04",
            "current_spend": 1000.0,
            "budget": 1000.0,
            "attempts": budget_notifications.MAX_DELIVERY_ATTEMPTS,
        }
        database = MagicMock()
        database.__getitem__.return_value = outbox

        with patch("services.budget_notifications.send_budget_alert", side_effect=OSError):
            self.assertTrue(budget_notifications.process_one_outbox_message(database))

        self.assertEqual(outbox.update_one.call_args.args[1]["$set"]["status"], "failed")

    def test_email_template_shows_month_threshold_and_inr_amounts(self):
        with patch("services.email_sender._send_email") as send:
            send_budget_alert(
                "user@example.test",
                75,
                "2026-04",
                750.0,
                1000.0,
            )

        self.assertEqual(send.call_args.args[0], "user@example.test")
        self.assertIn("April 2026", send.call_args.args[1])
        self.assertIn("₹750.00", send.call_args.args[2])
        self.assertIn("₹1,000.00", send.call_args.args[2])


if __name__ == "__main__":
    unittest.main()
