"""Bootstrap a dedicated standalone twice, keeping users, access token and data stable."""

import os
from unittest.mock import patch

from pymongo import MongoClient
from pymongo.errors import OperationFailure

from core.control import private_file
from core.documents import Document, load_document, string_field
from tests.workspace import WorkspaceTest
from tools.local_deployment import DATABASE, database, mongo_uri, provision


class DeploymentTests(WorkspaceTest):
    def test_provision_restart_and_read_only_account(self):
        with patch.dict(os.environ, {"AIOS_LOCAL_ROOT": str(self.root)}):
            provision(self.root)
            root = self.root / "secrets/local"
            initial = private_file(root / "admin.token")
            creds = load_document(private_file(root / "database.json"))
            with (
                database(self.root),
                MongoClient[Document](
                    mongo_uri(
                        self.root, "controller", string_field(creds, "controller")
                    )
                ) as client,
            ):
                _ = client[DATABASE].markers.insert_one({"_id": "restart"})
            provision(self.root)
            self.assertEqual(private_file(root / "admin.token"), initial)
            with (
                database(self.root),
                MongoClient[Document](
                    mongo_uri(self.root, "reader", string_field(creds, "reader"))
                ) as reader,
            ):
                self.assertIsNotNone(
                    reader[DATABASE].markers.find_one({"_id": "restart"})
                )
                with self.assertRaises(OperationFailure):
                    _ = reader[DATABASE].markers.insert_one({"_id": "denied"})
