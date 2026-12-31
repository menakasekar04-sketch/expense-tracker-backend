import asyncio
import unittest
from datetime import datetime
from unittest.mock import MagicMock, patch

from bson import ObjectId
from fastapi import HTTPException
from jose import jwt
from pydantic import ValidationError

from routes import users as user_routes


class UserProfileUpdateTests(unittest.TestCase):
    def setUp(self):
        self.user_id = ObjectId()
        self.current_user = {
            "_id": self.user_id,
            "username": "old-name",
            "email": "old@example.com",
            "email_normalized": "old@example.com",
            "email_verified": False,
            "auth_identities": [],
            "budget": 0.0,
            "total_spent": 0.0,
            "created_at": datetime.utcnow(),
            "password": "existing-password-hash",
        }

    def test_profile_update_changes_only_profile_fields(self):
        collection = MagicMock()
        collection.update_one.return_value.matched_count = 1
        updated_user = {
            **self.current_user,
            "username": "new-name",
            "full_name": "New Name",
        }
        with (
            patch("routes.users.get_user_id_by_username", return_value=None),
            patch("routes.users.get_collection_users", return_value=collection),
            patch("routes.users.get_user_by_id", return_value=updated_user),
        ):
            result = asyncio.run(user_routes.update_user_profile(
                user_routes.UserProfileUpdate(
                    username="new-name",
                    full_name=" New Name ",
                ),
                self.current_user,
            ))

        updated_fields = collection.update_one.call_args.args[1]["$set"]
        self.assertEqual(updated_fields["username"], "new-name")
        self.assertEqual(updated_fields["full_name"], "New Name")
        self.assertNotIn("email", updated_fields)
        self.assertEqual(result.username, "new-name")

    def test_profile_update_rejects_email_as_a_profile_field(self):
        with self.assertRaises(ValidationError):
            user_routes.UserProfileUpdate(
                username="new-name",
                email="new@example.com",
            )

    def test_duplicate_username_preserves_database_and_returns_conflict(self):
        collection = MagicMock()
        with (
            patch("routes.users.get_user_id_by_username", return_value="another-user"),
            patch("routes.users.get_collection_users", return_value=collection),
            self.assertRaises(HTTPException) as error,
        ):
            asyncio.run(user_routes.update_user_profile(
                user_routes.UserProfileUpdate(username="taken"),
                self.current_user,
            ))

        self.assertEqual(error.exception.status_code, 409)
        collection.update_one.assert_not_called()

    def test_email_change_consumes_a_bound_credential_and_keeps_stable_account(self):
        new_email = "new@example.com"
        credential = jwt.encode(
            {
                "sub": str(self.user_id),
                "email": new_email,
                "old_email": "old@example.com",
                "purpose": "email_change",
                "jti": "email-change-id",
            },
            user_routes.SECRET_KEY,
            algorithm=user_routes.ALGORITHM,
        )
        collection = MagicMock()
        collection.update_one.return_value.matched_count = 1
        updated_user = {
            **self.current_user,
            "email": new_email,
            "email_normalized": new_email,
            "email_verified": True,
        }
        with (
            patch("routes.users.get_user_by_email", return_value=None),
            patch(
                "routes.users.consume_signup_credential",
                return_value=True,
            ) as consume,
            patch("routes.users.get_collection_users", return_value=collection),
            patch("routes.users.get_user_by_id", return_value=updated_user),
        ):
            result = user_routes.change_user_email(
                user_routes.EmailChangeApply(
                    email=new_email,
                    email_change_credential=credential,
                ),
                self.current_user,
            )

        consume.assert_called_once_with(
            new_email,
            "email-change-id",
            purpose="email_change",
            user_id=str(self.user_id),
        )
        self.assertEqual(collection.update_one.call_args.args[0]["_id"], self.user_id)
        self.assertEqual(result.email, new_email)
        self.assertTrue(result.email_verified)

    def test_alerts_cannot_be_enabled_for_unverified_email(self):
        self.current_user["email_verified"] = False
        with (
            patch("routes.users.get_collection_users") as get_collection,
            self.assertRaises(HTTPException) as error,
        ):
            user_routes.update_budget_email_preferences(
                user_routes.BudgetEmailPreferences(enabled=True),
                self.current_user,
            )

        self.assertEqual(error.exception.status_code, 400)
        get_collection.assert_not_called()

    def test_budget_change_rechecks_monthly_thresholds_with_the_previous_budget(self):
        updated_user = {**self.current_user, "budget": 500.0}
        with (
            patch("services.budget_notifications.capture_monthly_spend", return_value=600.0) as capture,
            patch("services.budget_notifications.evaluate_budget_thresholds") as evaluate,
            patch("utils.db.update_budget", return_value=True),
            patch("routes.users.get_user_by_id", return_value=updated_user),
        ):
            result = asyncio.run(user_routes.update_user_budget(
                {"budget": 500},
                self.current_user,
            ))

        period = capture.call_args.args[1]
        self.assertEqual(result.budget, 500.0)
        capture.assert_called_once_with(str(self.user_id), period)
        evaluate.assert_called_once_with(
            str(self.user_id),
            period,
            600.0,
            previous_budget=0.0,
        )

    def test_oauth_only_user_can_set_a_password_from_an_authenticated_session(self):
        self.current_user.pop("password")
        collection = MagicMock()
        collection.update_one.return_value.matched_count = 1
        updated_user = {**self.current_user, "password": "new-password-hash"}
        with (
            patch("routes.users.get_collection_users", return_value=collection),
            patch("routes.users.get_password_hash", return_value="new-password-hash"),
            patch("routes.users.get_user_by_id", return_value=updated_user),
        ):
            result = user_routes.update_user_password(
                user_routes.UserPasswordUpdate(new_password="strong-password"),
                self.current_user,
            )

        self.assertEqual(
            collection.update_one.call_args.args[1]["$set"]["password"],
            "new-password-hash",
        )
        self.assertTrue(result.has_password)


if __name__ == "__main__":
    unittest.main()
