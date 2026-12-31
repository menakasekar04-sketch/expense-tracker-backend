import os
import unittest
from unittest.mock import MagicMock, patch

from pymongo.errors import ServerSelectionTimeoutError

from utils import db as database_utils


class DatabaseHealthTests(unittest.TestCase):
    def setUp(self):
        self.db_patcher = patch.object(database_utils, "db", None)
        self.client_patcher = patch.object(database_utils, "mongo_client", None)
        self.db_patcher.start()
        self.client_patcher.start()
        self.addCleanup(self.db_patcher.stop)
        self.addCleanup(self.client_patcher.stop)

    def test_database_initialization_uses_bounded_connection_timeouts(self):
        client = MagicMock()
        database = MagicMock()
        users_collection = MagicMock()
        outbox_collection = MagicMock()
        database.__getitem__.side_effect = {
            "users": users_collection,
            "budget_email_outbox": outbox_collection,
        }.__getitem__
        client.__getitem__.return_value = database
        with (
            patch.dict(os.environ, {
                "DATABASE_URL": "mongodb://example.test",
                "DATABASE_NAME": "test_database",
                "COLLECTION_USERS": "users",
            }),
            patch("utils.db.MongoClient", return_value=client) as client_factory,
        ):
            result = database_utils.get_db()

        self.assertIs(result, database)
        client_factory.assert_called_once_with(
            "mongodb://example.test",
            serverSelectionTimeoutMS=5000,
            connectTimeoutMS=5000,
            socketTimeoutMS=10000,
        )
        client.admin.command.assert_called_once_with("ping")
        self.assertEqual(users_collection.create_index.call_count, 2)
        self.assertEqual(outbox_collection.create_index.call_count, 2)
        self.assertEqual(
            outbox_collection.create_index.call_args_list[0].kwargs["unique"],
            True,
        )

    def test_unavailable_database_is_reported_and_failed_client_closed(self):
        client = MagicMock()
        client.admin.command.side_effect = ServerSelectionTimeoutError("unavailable")
        with (
            patch.dict(os.environ, {
                "DATABASE_URL": "mongodb://example.test",
                "DATABASE_NAME": "test_database",
                "COLLECTION_USERS": "users",
            }),
            patch("utils.db.MongoClient", return_value=client),
            patch.object(database_utils, "get_db", wraps=database_utils.get_db) as get_db,
            self.assertLogs("utils.db", level="ERROR"),
        ):
            self.assertIsNone(database_utils.get_db())
            get_db.assert_called_once()

        client.close.assert_called_once()
        self.assertIsNone(database_utils.db)
        with patch.object(database_utils, "get_db", return_value=None):
            self.assertFalse(database_utils.check_db_connection())

    def test_health_check_pings_cached_database(self):
        client = MagicMock()
        database = MagicMock()
        database.client = client
        with patch.object(database_utils, "get_db", return_value=database):
            self.assertTrue(database_utils.check_db_connection())

        client.admin.command.assert_called_once_with("ping")

    def test_close_db_closes_cached_client_without_reconnecting(self):
        client = MagicMock()
        with (
            patch.object(database_utils, "mongo_client", client),
            patch.object(database_utils, "db", MagicMock()),
            patch.object(database_utils, "get_db") as get_db,
        ):
            database_utils.close_db()

        client.close.assert_called_once()
        get_db.assert_not_called()


if __name__ == "__main__":
    unittest.main()
