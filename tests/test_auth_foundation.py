import unittest
import asyncio
import os
import sys
from datetime import datetime
from unittest.mock import MagicMock, patch

from fastapi.security import HTTPAuthorizationCredentials

from scripts.migrate_auth_foundation import audit_users, main as migrate_main, migrate_users
from routes import users as user_routes
from utils.db import validate_schema
from utils.integration_config import validate_integration_config


class AuthFoundationMigrationTests(unittest.TestCase):
    def test_password_is_optional_and_unverified_timestamp_can_be_null(self):
        user = {
            "username": "social-user",
            "email": "social@example.com",
            "email_verified_at": None,
            "created_at": datetime.now(),
            "expenses_id": [],
            "budget": 0.0,
            "total_spent": 0.0,
            "transactions_id": [],
        }

        self.assertTrue(validate_schema("users", user))

    def test_audit_reports_case_insensitive_email_collisions(self):
        users = [
            {"_id": "first", "email": "Person@example.com"},
            {"_id": "second", "email": " person@EXAMPLE.com "},
        ]

        duplicates, invalid_email_ids, duplicate_usernames, duplicate_ids, invalid_ids, invalid_usernames = audit_users(users)

        self.assertEqual(duplicates, {
            "person@example.com": ["first", "second"],
        })
        self.assertEqual(invalid_email_ids, [])
        self.assertEqual(duplicate_usernames, {})
        self.assertEqual(duplicate_ids, {})
        self.assertEqual(invalid_ids, [])
        self.assertEqual(invalid_usernames, ["first", "second"])

    def test_migration_adds_legacy_defaults_without_overwriting_existing_data(self):
        users_collection = MagicMock()
        users = [
            {
                "_id": "legacy",
                "email": "Old.User@example.com",
                "password": "existing-password-hash",
                "created_at": "created",
            },
            {
                "_id": "verified",
                "email": "verified@example.com",
                "email_verified": True,
                "budget_email_enabled": True,
                "auth_identities": [{"provider": "google", "provider_subject": "123"}],
            },
        ]

        updated_count = migrate_users(users_collection, users)

        self.assertEqual(updated_count, 2)
        first_update = users_collection.update_one.call_args_list[0].args[1]["$set"]
        self.assertEqual(first_update["email_normalized"], "old.user@example.com")
        self.assertFalse(first_update["email_verified"])
        self.assertIsNone(first_update["email_verified_at"])
        self.assertEqual(first_update["auth_identities"], [])
        self.assertEqual(first_update["updated_at"], "created")
        second_update = users_collection.update_one.call_args_list[1].args[1]["$set"]
        self.assertNotIn("email_verified", second_update)
        self.assertNotIn("budget_email_enabled", second_update)
        self.assertNotIn("auth_identities", second_update)

    def test_audit_reports_records_without_email(self):
        (
            duplicates,
            invalid_email_ids,
            duplicate_usernames,
            duplicate_ids,
            invalid_ids,
            invalid_usernames,
        ) = audit_users([{"_id": "missing", "email": " "}])

        self.assertEqual(duplicates, {})
        self.assertEqual(invalid_email_ids, ["missing"])
        self.assertEqual(duplicate_usernames, {})
        self.assertEqual(duplicate_ids, {})
        self.assertEqual(invalid_ids, [])
        self.assertEqual(invalid_usernames, ["missing"])

    def test_audit_reports_username_and_provider_identity_collisions(self):
        users = [
            {
                "_id": "first",
                "email": "first@example.com",
                "username": "duplicate",
                "auth_identities": [{
                    "provider": "google",
                    "provider_subject": "provider-user",
                }],
            },
            {
                "_id": "second",
                "email": "second@example.com",
                "username": "duplicate",
                "auth_identities": [{
                    "provider": "google",
                    "provider_subject": "provider-user",
                }],
            },
        ]

        (
            duplicate_emails,
            invalid_emails,
            duplicate_usernames,
            duplicate_identities,
            invalid_identities,
            invalid_usernames,
        ) = audit_users(users)

        self.assertEqual(duplicate_emails, {})
        self.assertEqual(invalid_emails, [])
        self.assertEqual(duplicate_usernames, {"duplicate": ["first", "second"]})
        self.assertEqual(
            duplicate_identities,
            {"google/provider-user": ["first", "second"]},
        )
        self.assertEqual(invalid_identities, [])
        self.assertEqual(invalid_usernames, [])

    def test_apply_refuses_to_create_indexes_when_collisions_exist(self):
        client = MagicMock()
        users_collection = client.__getitem__.return_value.__getitem__.return_value
        users_collection.find.return_value = iter([
            {"_id": "first", "email": "same@example.com", "username": "first"},
            {"_id": "second", "email": "SAME@example.com", "username": "second"},
        ])
        with (
            patch.dict(os.environ, {
                "DATABASE_NAME": "test_database",
                "COLLECTION_USERS": "users",
            }),
            patch.object(sys, "argv", ["migrate_auth_foundation", "--apply"]),
            patch("scripts.migrate_auth_foundation.MongoClient", return_value=client),
        ):
            result = migrate_main()

        self.assertEqual(result, 2)
        users_collection.create_index.assert_not_called()
        users_collection.update_one.assert_not_called()
        client.close.assert_called_once()


class IntegrationConfigTests(unittest.TestCase):
    def test_optional_integrations_need_no_credentials_when_disabled(self):
        validate_integration_config({})

    def test_enabled_email_integration_reports_missing_configuration(self):
        with self.assertRaisesRegex(RuntimeError, "SMTP_HOST.*SMTP_PASSWORD"):
            validate_integration_config({"EMAIL_VERIFICATION_ENABLED": "true"})

    def test_gmail_smtp_configuration_uses_hostname_and_supported_tls_port(self):
        settings = {
            "EMAIL_VERIFICATION_ENABLED": "true",
            "OTP_HASH_SECRET": "x" * 32,
            "SMTP_HOST": "smtp.gmail.com",
            "SMTP_PORT": "587",
            "SMTP_USERNAME": "college.project@gmail.com",
            "SMTP_PASSWORD": "gmail-app-password",
            "SMTP_FROM_EMAIL": "college.project@gmail.com",
            "FRONTEND_URL": "http://localhost:3000",
        }
        validate_integration_config(settings)

    def test_smtp_host_rejects_web_urls_and_smtp_port_is_explicit(self):
        settings = {
            "BUDGET_EMAIL_ALERTS_ENABLED": "true",
            "SMTP_HOST": "https://gmail.com",
            "SMTP_PORT": "587",
            "SMTP_USERNAME": "college.project@gmail.com",
            "SMTP_PASSWORD": "gmail-app-password",
            "SMTP_FROM_EMAIL": "college.project@gmail.com",
        }
        with self.assertRaisesRegex(RuntimeError, "without a URL scheme or port"):
            validate_integration_config(settings)

        settings["SMTP_HOST"] = "smtp.gmail.com"
        settings["SMTP_PORT"] = "25"
        with self.assertRaisesRegex(RuntimeError, "Gmail SMTP_PORT.*465 \\(SSL\\) or 587 \\(STARTTLS\\)"):
            validate_integration_config(settings)

    def test_enabled_oauth_requires_credentials_and_valid_callback_url(self):
        settings = {
            "GOOGLE_OAUTH_ENABLED": "true",
            "GOOGLE_CLIENT_ID": "client-id",
            "GOOGLE_CLIENT_SECRET": "client-secret",
            "GOOGLE_REDIRECT_URI": "not-a-url",
            "FRONTEND_URL": "https://app.example.com",
        }

        with self.assertRaisesRegex(RuntimeError, "GOOGLE_REDIRECT_URI"):
            validate_integration_config(settings)

    def test_enabled_github_oauth_validates_app_type(self):
        settings = {
            "GITHUB_OAUTH_ENABLED": "true",
            "GITHUB_APP_TYPE": "github_app",
            "GITHUB_CLIENT_ID": "client-id",
            "GITHUB_CLIENT_SECRET": "client-secret",
            "GITHUB_REDIRECT_URI": "http://localhost:8000/users/oauth/github/callback",
            "FRONTEND_URL": "http://localhost:3000",
        }
        validate_integration_config(settings)

        settings["GITHUB_APP_TYPE"] = "unknown"
        with self.assertRaisesRegex(RuntimeError, "GITHUB_APP_TYPE"):
            validate_integration_config(settings)


class JwtSubjectCompatibilityTests(unittest.TestCase):
    def test_stable_id_subject_resolves_by_user_id(self):
        user = {"_id": "507f1f77bcf86cd799439011"}
        credentials = HTTPAuthorizationCredentials(
            scheme="Bearer",
            credentials="token",
        )
        with (
            patch("routes.users.jwt.decode", return_value={"sub": user["_id"]}),
            patch("routes.users.get_user_by_id", return_value=user) as get_by_id,
            patch("routes.users.get_user_by_email") as get_by_email,
        ):
            result = asyncio.run(user_routes.get_current_user(credentials))

        self.assertIs(result, user)
        get_by_id.assert_called_once_with(user["_id"])
        get_by_email.assert_not_called()

    def test_legacy_email_subject_remains_supported(self):
        user = {"email": "legacy@example.com"}
        credentials = HTTPAuthorizationCredentials(
            scheme="Bearer",
            credentials="token",
        )
        with (
            patch("routes.users.jwt.decode", return_value={"sub": user["email"]}),
            patch("routes.users.get_user_by_email", return_value=user) as get_by_email,
            patch("routes.users.get_user_by_id") as get_by_id,
        ):
            result = asyncio.run(user_routes.get_current_user(credentials))

        self.assertIs(result, user)
        get_by_email.assert_called_once_with(user["email"])
        get_by_id.assert_not_called()


if __name__ == "__main__":
    unittest.main()
