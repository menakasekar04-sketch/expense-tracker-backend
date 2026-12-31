import hashlib
import os
import unittest
from urllib.parse import parse_qs, urlparse
from unittest.mock import MagicMock, patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
import httpx
from jose import jwt
from jose.exceptions import JWTClaimsError

from routes import users as user_routes
from services import oauth
from services.oauth import OAuthFlowError, OAuthIdentity


def _b64url(value: int) -> str:
    import base64

    raw = value.to_bytes((value.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


class OAuthFlowTests(unittest.TestCase):
    def test_authorization_url_persists_state_and_uses_pkce(self):
        database = MagicMock()
        collection = database.__getitem__.return_value
        environment = {
            "GOOGLE_OAUTH_ENABLED": "true",
            "GOOGLE_CLIENT_ID": "google-client",
            "GOOGLE_CLIENT_SECRET": "google-secret",
            "GOOGLE_REDIRECT_URI": "https://api.example.test/users/oauth/google/callback",
        }
        with (
            patch.dict(os.environ, environment),
            patch("services.oauth.get_db", return_value=database),
        ):
            authorization_url = oauth.create_authorization_url("google", "login")

        parsed = urlparse(authorization_url)
        params = parse_qs(parsed.query)
        self.assertEqual(parsed.netloc, "accounts.google.com")
        self.assertEqual(params["response_type"], ["code"])
        self.assertEqual(params["code_challenge_method"], ["S256"])
        self.assertEqual(params["redirect_uri"], [environment["GOOGLE_REDIRECT_URI"]])
        self.assertTrue(params["state"][0])
        self.assertTrue(params["nonce"][0])
        stored_state = collection.insert_one.call_args.args[0]
        self.assertNotEqual(stored_state["_id"], params["state"][0])
        self.assertEqual(stored_state["mode"], "login")
        self.assertEqual(stored_state["nonce"], params["nonce"][0])
        self.assertTrue(stored_state["code_verifier"])

    def test_github_app_authorization_omits_oauth_app_scopes(self):
        database = MagicMock()
        environment = {
            "GITHUB_OAUTH_ENABLED": "true",
            "GITHUB_APP_TYPE": "github_app",
            "GITHUB_CLIENT_ID": "github-app-client",
            "GITHUB_CLIENT_SECRET": "github-app-secret",
            "GITHUB_REDIRECT_URI": "http://localhost:8000/users/oauth/github/callback",
        }
        with (
            patch.dict(os.environ, environment),
            patch("services.oauth.get_db", return_value=database),
        ):
            authorization_url = oauth.create_authorization_url("github", "login")

        params = parse_qs(urlparse(authorization_url).query)
        self.assertEqual(urlparse(authorization_url).netloc, "github.com")
        self.assertNotIn("response_type", params)
        self.assertNotIn("scope", params)
        self.assertEqual(params["code_challenge_method"], ["S256"])

    def test_github_oauth_app_authorization_keeps_email_scopes(self):
        database = MagicMock()
        environment = {
            "GITHUB_OAUTH_ENABLED": "true",
            "GITHUB_APP_TYPE": "oauth_app",
            "GITHUB_CLIENT_ID": "github-oauth-client",
            "GITHUB_CLIENT_SECRET": "github-oauth-secret",
            "GITHUB_REDIRECT_URI": "http://localhost:8000/users/oauth/github/callback",
        }
        with (
            patch.dict(os.environ, environment),
            patch("services.oauth.get_db", return_value=database),
        ):
            authorization_url = oauth.create_authorization_url("github", "login")

        params = parse_qs(urlparse(authorization_url).query)
        self.assertNotIn("response_type", params)
        self.assertEqual(params["scope"], ["read:user user:email"])

    def test_google_id_token_signature_claims_and_verified_email_are_checked(self):
        private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        public_numbers = private_key.public_key().public_numbers()
        jwk = {
            "kty": "RSA",
            "kid": "test-key",
            "use": "sig",
            "alg": "RS256",
            "n": _b64url(public_numbers.n),
            "e": _b64url(public_numbers.e),
        }
        client_id = "google-client"
        nonce = "oauth-nonce"
        access_token = "google-access-token"
        token = jwt.encode(
            {
                "iss": "https://accounts.google.com",
                "sub": "google-subject",
                "aud": client_id,
                "exp": 4_102_444_800,
                "email": "Person@example.com",
                "email_verified": True,
                "name": "Person Name",
                "nonce": nonce,
                "at_hash": jwt.calculate_at_hash(access_token, hashlib.sha256),
            },
            private_key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            ),
            algorithm="RS256",
            headers={"kid": "test-key"},
        )
        response = MagicMock()
        response.json.return_value = {"keys": [jwk]}
        client = MagicMock()
        client.__enter__.return_value.get.return_value = response
        with (
            patch.dict(os.environ, {
                "GOOGLE_OAUTH_ENABLED": "true",
                "GOOGLE_CLIENT_ID": client_id,
                "GOOGLE_CLIENT_SECRET": "google-secret",
                "GOOGLE_REDIRECT_URI": "https://api.example.test/callback",
            }),
            patch("services.oauth.httpx.Client", return_value=client),
        ):
            identity = oauth._google_identity(
                {"id_token": token, "access_token": access_token},
                nonce,
            )

        self.assertEqual(identity.provider, "google")
        self.assertEqual(identity.subject, "google-subject")
        self.assertEqual(identity.email, "person@example.com")
        self.assertEqual(identity.display_name, "Person Name")

    def test_unverified_google_email_is_rejected(self):
        identity = OAuthIdentity(
            provider="google",
            subject="google-subject",
            email="existing@example.com",
            display_name="Existing",
            username="existing",
        )
        with (
            patch("services.oauth.get_collection_users", return_value=MagicMock()),
            patch("services.oauth.get_user_by_provider_identity", return_value=None),
            patch(
                "services.oauth.get_user_by_email",
                return_value={"_id": "existing-user"},
            ),
            self.assertRaises(OAuthFlowError) as error,
        ):
            oauth.find_or_create_oauth_user(identity)

        self.assertEqual(error.exception.code, "account_link_required")

    def test_google_missing_id_token_logs_safe_validation_context(self):
        with (
            patch.dict(os.environ, {
                "GOOGLE_OAUTH_ENABLED": "true",
                "GOOGLE_CLIENT_ID": "google-client",
                "GOOGLE_CLIENT_SECRET": "google-secret",
                "GOOGLE_REDIRECT_URI": "https://api.example.test/callback",
            }),
            self.assertLogs("services.oauth", level="WARNING") as logs,
            self.assertRaises(OAuthFlowError) as error,
        ):
            oauth._google_identity({}, "expected-nonce")

        self.assertEqual(error.exception.code, "provider_rejected")
        self.assertIn("did not contain an ID token", logs.output[0])
        self.assertNotIn("google-secret", "\n".join(logs.output))

    def test_google_at_hash_requires_matching_access_token(self):
        private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        public_numbers = private_key.public_key().public_numbers()
        jwk = {
            "kty": "RSA",
            "kid": "at-hash-key",
            "use": "sig",
            "alg": "RS256",
            "n": _b64url(public_numbers.n),
            "e": _b64url(public_numbers.e),
        }
        client_id = "google-client"
        access_token = "google-access-token"
        token = jwt.encode(
            {
                "iss": "https://accounts.google.com",
                "sub": "google-subject",
                "aud": client_id,
                "exp": 4_102_444_800,
                "email": "Person@example.com",
                "email_verified": True,
                "nonce": "oauth-nonce",
                "at_hash": jwt.calculate_at_hash(access_token, hashlib.sha256),
            },
            private_key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            ),
            algorithm="RS256",
            headers={"kid": "at-hash-key"},
        )
        response = MagicMock()
        response.json.return_value = {"keys": [jwk]}
        client = MagicMock()
        client.__enter__.return_value.get.return_value = response
        environment = {
            "GOOGLE_OAUTH_ENABLED": "true",
            "GOOGLE_CLIENT_ID": client_id,
            "GOOGLE_CLIENT_SECRET": "google-secret",
            "GOOGLE_REDIRECT_URI": "https://api.example.test/callback",
        }

        with (
            patch.dict(os.environ, environment),
            patch("services.oauth.httpx.Client", return_value=client),
        ):
            with self.assertRaises(OAuthFlowError) as error:
                oauth._google_identity({"id_token": token}, "oauth-nonce")

        self.assertEqual(error.exception.code, "provider_rejected")

    def test_jwt_claim_failures_are_reported_as_safe_reason_categories(self):
        self.assertEqual(
            oauth._jwt_claim_failure_reason(JWTClaimsError("Invalid audience")),
            "invalid_audience",
        )
        self.assertEqual(
            oauth._jwt_claim_failure_reason(JWTClaimsError("Invalid issuer")),
            "invalid_issuer",
        )
        self.assertEqual(
            oauth._jwt_claim_failure_reason(JWTClaimsError("Invalid claim format in token")),
            "invalid_audience_format",
        )
        self.assertEqual(
            oauth._jwt_claim_failure_reason(
                JWTClaimsError("No access_token provided to compare against at_hash claim.")
            ),
            "invalid_access_token_hash",
        )

    def test_oauth_only_user_cannot_unlink_its_only_login_method(self):
        current_user = {
            "_id": "user-1",
            "password": None,
            "auth_identities": [{"provider": "google", "provider_subject": "sub"}],
        }

        with self.assertRaises(HTTPException) as error:
            user_routes.unlink_oauth_provider("google", current_user)

        self.assertEqual(error.exception.status_code, 409)

    def test_exchange_code_is_hashed_and_single_use_filter_is_atomic(self):
        database = MagicMock()
        exchanges = database.__getitem__.return_value
        exchanges.find_one_and_update.return_value = {"user_id": "user-123"}
        with patch("services.oauth.get_db", return_value=database):
            user_id = oauth.consume_oauth_exchange_code("temporary-code")

        query, update = exchanges.find_one_and_update.call_args.args
        self.assertNotEqual(query["_id"], "temporary-code")
        self.assertFalse(query["consumed"])
        self.assertIn("expires_at", query)
        self.assertTrue(update["$set"]["consumed"])
        self.assertEqual(user_id, "user-123")

    def test_token_exchange_logs_provider_status_and_classifies_client_errors(self):
        request = httpx.Request("POST", "https://oauth2.googleapis.com/token")
        response = httpx.Response(
            400,
            request=request,
            json={"error": "invalid_client"},
        )
        client = MagicMock()
        client.__enter__.return_value.post.return_value = response
        environment = {
            "GOOGLE_OAUTH_ENABLED": "true",
            "GOOGLE_CLIENT_ID": "google-client",
            "GOOGLE_CLIENT_SECRET": "must-not-appear-in-logs",
            "GOOGLE_REDIRECT_URI": "http://localhost:8000/users/oauth/google/callback",
        }

        with (
            patch.dict(os.environ, environment),
            patch("services.oauth.httpx.Client", return_value=client),
            self.assertLogs("services.oauth", level="WARNING") as logs,
            self.assertRaises(OAuthFlowError) as error,
        ):
            oauth._exchange_code(
                "google",
                "temporary-code",
                "code-verifier",
                environment["GOOGLE_REDIRECT_URI"],
            )

        self.assertEqual(error.exception.code, "provider_rejected")
        self.assertIn(
            "provider=google stage=token_exchange status=400 provider_error=invalid_client",
            logs.output[0],
        )
        self.assertNotIn("must-not-appear-in-logs", "\n".join(logs.output))
        self.assertEqual(
            client.__enter__.return_value.post.call_args.kwargs["data"]["grant_type"],
            "authorization_code",
        )

    def test_token_exchange_keeps_server_errors_as_provider_unavailable(self):
        request = httpx.Request("POST", "https://github.com/login/oauth/access_token")
        response = httpx.Response(503, request=request, json={"error": "server_error"})
        client = MagicMock()
        client.__enter__.return_value.post.return_value = response
        environment = {
            "GITHUB_OAUTH_ENABLED": "true",
            "GITHUB_CLIENT_ID": "github-client",
            "GITHUB_CLIENT_SECRET": "github-secret",
            "GITHUB_REDIRECT_URI": "http://localhost:8000/users/oauth/github/callback",
        }

        with (
            patch.dict(os.environ, environment),
            patch("services.oauth.httpx.Client", return_value=client),
            self.assertLogs("services.oauth", level="WARNING") as logs,
            self.assertRaises(OAuthFlowError) as error,
        ):
            oauth._exchange_code(
                "github",
                "temporary-code",
                "code-verifier",
                environment["GITHUB_REDIRECT_URI"],
            )

        self.assertEqual(error.exception.code, "provider_unavailable")
        self.assertIn("provider=github stage=token_exchange status=503", logs.output[0])
        self.assertNotIn(
            "grant_type",
            client.__enter__.return_value.post.call_args.kwargs["data"],
        )

    def test_github_email_lookup_logs_safe_scope_diagnostic(self):
        user_response = httpx.Response(
            200,
            request=httpx.Request("GET", "https://api.github.com/user"),
            json={"id": 123, "login": "test-user"},
        )
        email_response = httpx.Response(
            403,
            request=httpx.Request("GET", "https://api.github.com/user/emails"),
            headers={"X-OAuth-Scopes": "read:user"},
            json={"message": "Resource not accessible by integration"},
        )
        client = MagicMock()
        client.__enter__.return_value.get.side_effect = [
            user_response,
            email_response,
        ]

        with (
            patch.dict(os.environ, {"GITHUB_APP_TYPE": "github_app"}),
            patch("services.oauth.httpx.Client", return_value=client),
            self.assertLogs("services.oauth", level="WARNING") as logs,
            self.assertRaises(OAuthFlowError) as error,
        ):
            oauth._github_identity({"access_token": "temporary-access-token"})

        self.assertEqual(error.exception.code, "provider_rejected")
        self.assertIn(
            "provider=github stage=email_lookup status=403 "
            "provider_error=insufficient_permissions permission_model=github_app",
            logs.output[0],
        )
        self.assertNotIn("required_scope_status", logs.output[0])
        self.assertNotIn("temporary-access-token", "\n".join(logs.output))


if __name__ == "__main__":
    unittest.main()
