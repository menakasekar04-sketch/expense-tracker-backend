import asyncio
import hashlib
import hmac
import os
import unittest
from unittest.mock import MagicMock, patch

from bson import ObjectId
from fastapi import HTTPException
from jose import jwt
from pydantic import ValidationError

from routes import users as user_routes
from services.email_verification import (
    VerificationCodeInvalid,
    VerificationDeliveryFailed,
    VerificationIpRateLimited,
    consume_signup_credential,
    request_verification_code,
    verify_verification_code,
)


class EmailVerificationTests(unittest.TestCase):
    def setUp(self):
        self.database = MagicMock()
        self.collections = {}
        self.database.__getitem__.side_effect = lambda name: self.collections.setdefault(name, MagicMock())
        self.rate_limits = self.database["auth_rate_limits"]
        self.rate_limits.find_one_and_update.return_value = {"request_accepted": True}

    def test_registration_rejects_missing_signup_credential(self):
        with self.assertRaises(ValidationError):
            user_routes.UserCreate(
                username="new-user",
                email="new@example.com",
                password="password",
            )

    def test_account_creation_consumes_verified_credential_and_marks_email_verified(self):
        email = "new@example.com"
        credential = jwt.encode(
            {
                "sub": email,
                "purpose": "signup",
                "jti": "one-time-credential-id",
            },
            user_routes.SECRET_KEY,
            algorithm=user_routes.ALGORITHM,
        )
        created_user = {
            "_id": ObjectId(),
            "username": "new-user",
            "email": email,
            "full_name": "New User",
            "budget": 100.0,
            "total_spent": 0.0,
            "created_at": user_routes.datetime.utcnow(),
        }

        with (
            patch("routes.users.get_user_by_email", side_effect=[None, created_user]),
            patch("routes.users.get_user_id_by_username", return_value=None),
            patch("routes.users.consume_signup_credential", return_value=True) as consume,
            patch("routes.users.insert_user", return_value=True) as insert,
            patch("routes.users.get_password_hash", return_value="password-hash"),
            patch("routes.users.create_access_token", return_value="access-token") as token,
        ):
            result = asyncio.run(user_routes.register_user(user_routes.UserCreate(
                username="new-user",
                email=email,
                password="password",
                signup_credential=credential,
                full_name="New User",
                budget=100.0,
            )))

        consume.assert_called_once_with(email, "one-time-credential-id")
        inserted_user = insert.call_args.args[0]
        self.assertTrue(inserted_user["email_verified"])
        self.assertEqual(inserted_user["email_normalized"], email)
        self.assertEqual(inserted_user["password"], "password-hash")
        self.assertEqual(token.call_args.kwargs["data"]["sub"], str(created_user["_id"]))
        self.assertEqual(result.access_token, "access-token")

    def test_registration_refuses_credentials_with_wrong_purpose_or_email(self):
        token = jwt.encode(
            {
                "sub": "other@example.com",
                "purpose": "login",
                "jti": "credential-id",
            },
            user_routes.SECRET_KEY,
            algorithm=user_routes.ALGORITHM,
        )
        user = user_routes.UserCreate(
            username="new-user",
            email="new@example.com",
            password="password",
            signup_credential=token,
        )

        with (
            patch("routes.users.insert_user") as insert,
            self.assertRaises(HTTPException) as error,
        ):
            asyncio.run(user_routes.register_user(user))

        self.assertEqual(error.exception.status_code, 400)
        insert.assert_not_called()

    def test_request_does_not_send_or_disclose_for_an_existing_account(self):
        users = self.database["users"]
        users.find_one.return_value = {"_id": "existing-user"}
        codes = self.database["email_verification_codes"]

        with (
            patch("services.email_verification.get_db", return_value=self.database),
            patch("services.email_verification.send_verification_code") as send_code,
        ):
            request_verification_code("EXISTING@example.com", "127.0.0.1")

        users.find_one.assert_called_once()
        codes.find_one_and_update.assert_not_called()
        send_code.assert_not_called()

    def test_valid_code_is_consumed_and_issues_hashed_single_use_credential(self):
        email = "user@example.com"
        code = "123456"
        secret = "s" * 40
        code_hash = hmac.new(
            secret.encode(),
            f"{email}:{code}".encode(),
            hashlib.sha256,
        ).hexdigest()
        codes = self.database["email_verification_codes"]
        codes.find_one_and_update.return_value = {"code_hash": code_hash}
        codes.delete_one.return_value.deleted_count = 1
        credentials = self.database["signup_credentials"]

        with (
            patch.dict(os.environ, {"OTP_HASH_SECRET": secret}),
            patch("services.email_verification.get_db", return_value=self.database),
        ):
            credential_id = verify_verification_code(email, code, "127.0.0.1")

        self.assertTrue(credential_id)
        codes.find_one_and_update.assert_called_once()
        codes.delete_one.assert_called_once()
        credential_record = credentials.insert_one.call_args.args[0]
        self.assertEqual(credential_record["email_normalized"], email)
        self.assertNotEqual(credential_record["_id"], credential_id)
        self.assertFalse(credential_record["consumed"])

    def test_invalid_code_increments_attempt_count_and_does_not_consume_code(self):
        codes = self.database["email_verification_codes"]
        codes.find_one_and_update.return_value = {"code_hash": "not-the-code-hash"}

        with (
            patch.dict(os.environ, {"OTP_HASH_SECRET": "s" * 40}),
            patch("services.email_verification.get_db", return_value=self.database),
            self.assertRaises(VerificationCodeInvalid),
        ):
            verify_verification_code("user@example.com", "123456", "127.0.0.1")

        self.assertEqual(
            codes.find_one_and_update.call_args.args[1],
            {"$inc": {"attempts": 1}},
        )
        query = codes.find_one_and_update.call_args.args[0]
        self.assertEqual(query["attempts"], {"$lt": 5})
        self.assertIn("expires_at", query)
        codes.delete_one.assert_not_called()

    def test_request_ip_rate_limit_stops_before_account_lookup(self):
        self.rate_limits.find_one_and_update.return_value = {"request_accepted": False}
        users = self.database["users"]
        with (
            patch("services.email_verification.get_db", return_value=self.database),
            self.assertRaises(VerificationIpRateLimited),
        ):
            request_verification_code("user@example.com", "127.0.0.1")

        users.find_one.assert_not_called()

    def test_signup_credential_is_consumed_atomically_once(self):
        credentials = self.database["signup_credentials"]
        credentials.find_one_and_update.return_value = {"consumed": True}
        secret = "s" * 40
        credential_id = "single-use-id"
        with (
            patch.dict(os.environ, {"OTP_HASH_SECRET": secret}),
            patch("services.email_verification.get_db", return_value=self.database),
        ):
            self.assertTrue(consume_signup_credential("USER@example.com", credential_id))

        query, update = credentials.find_one_and_update.call_args.args
        expected_hash = hmac.new(
            secret.encode(),
            credential_id.encode(),
            hashlib.sha256,
        ).hexdigest()
        self.assertEqual(query["_id"], expected_hash)
        self.assertEqual(query["email_normalized"], "user@example.com")
        self.assertFalse(query["consumed"])
        self.assertTrue(update["$set"]["consumed"])

    def test_smtp_failure_keeps_server_side_resend_cooldown(self):
        users = self.database["users"]
        users.find_one.return_value = None
        codes = self.database["email_verification_codes"]
        codes.find_one_and_update.return_value = {"_id": "user@example.com"}

        with (
            patch.dict(os.environ, {"OTP_HASH_SECRET": "s" * 40}),
            patch("services.email_verification.get_db", return_value=self.database),
            patch(
                "services.email_verification.send_verification_code",
                side_effect=OSError("smtp connection failed"),
            ),
            self.assertRaises(VerificationDeliveryFailed),
        ):
            request_verification_code("user@example.com", "127.0.0.1")

        codes.delete_one.assert_not_called()
        request_filter = codes.find_one_and_update.call_args.args[0]
        self.assertIn("$or", request_filter)


if __name__ == "__main__":
    unittest.main()
