import unittest
from datetime import datetime
from unittest.mock import MagicMock, patch

from bson import ObjectId

from utils.db import update_budget


class UserProfileDatabaseTests(unittest.TestCase):
    def test_updating_budget_to_existing_value_succeeds(self):
        collection = MagicMock()
        collection.update_one.return_value.matched_count = 1
        collection.update_one.return_value.modified_count = 0

        with patch("utils.db.get_collection_users", return_value=collection):
            self.assertTrue(update_budget("507f1f77bcf86cd799439011", 500.0))

        args, kwargs = collection.update_one.call_args
        self.assertIsInstance(args[0]["_id"], ObjectId)
        self.assertEqual(args[1]["$set"]["budget"], 500.0)
        self.assertIsInstance(args[1]["$set"]["updated_at"], datetime)
        self.assertEqual(kwargs, {})

    def test_updating_budget_for_missing_user_fails(self):
        collection = MagicMock()
        collection.update_one.return_value.matched_count = 0

        with patch("utils.db.get_collection_users", return_value=collection):
            self.assertFalse(update_budget("507f1f77bcf86cd799439011", 500.0))
