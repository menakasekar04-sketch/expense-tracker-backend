import unittest
from types import SimpleNamespace
from unittest.mock import patch

from services.chat_agent import support_agent


class ChatAgentTests(unittest.TestCase):
    def test_chat_context_uses_inr_and_excludes_account_identifiers(self):
        user_context = {
            "user_id": "private-user-id",
            "username": "Private Name",
            "email": "private@example.com",
            "budget": 5000,
            "total_spent": 1200,
            "remaining_budget": 3800,
            "budget_utilization": 24,
            "total_transactions": 2,
            "recent_transactions": [
                SimpleNamespace(category="Food", amount=350, description="Cafe"),
            ],
            "top_categories": [
                SimpleNamespace(category="Food", total_amount=500, percentage_of_total=42),
            ],
            "monthly_trends": [
                SimpleNamespace(month="Dec", year=2026, total_amount=1200, transaction_count=2),
            ],
        }
        with patch(
            "services.chat_agent.stream_text",
            return_value=iter(["Your recent spending is in range."]),
        ) as stream:
            response = "".join(support_agent("How am I doing?", user_context))

        self.assertEqual(response, "Your recent spending is in range.")
        prompts = stream.call_args.args
        self.assertIn("INR 5,000.00", prompts[1])
        self.assertIn("INR 350.00", prompts[1])
        self.assertNotIn("$", prompts[1])
        self.assertNotIn("private-user-id", prompts[1])
        self.assertNotIn("Private Name", prompts[1])
        self.assertNotIn("private@example.com", prompts[1])
        self.assertEqual(stream.call_args.kwargs["timeout_seconds"], 25)


if __name__ == "__main__":
    unittest.main()
