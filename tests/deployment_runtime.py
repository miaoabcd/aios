"""Bootstrap a dedicated standalone twice, keeping users, access token and data stable."""

import os
from unittest.mock import patch

from pymongo import MongoClient
from pymongo.errors import OperationFailure

from core.control import private_file
from core.documents import Document, load_document, string_field
from tests.workspace import WorkspaceTest
from tools.local_deployment import DATABASE, database, mongo_uri, provision
from tools.operations import instance, verify_instance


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
                stable_id = instance(client[DATABASE])
                _ = client[DATABASE].markers.insert_one({"_id": "restart"})
            provision(self.root)
            self.assertEqual(private_file(root / "admin.token"), initial)
            with (
                database(self.root),
                MongoClient[Document](
                    mongo_uri(self.root, "reader", string_field(creds, "reader"))
                ) as reader,
            ):
                self.assertEqual(instance(reader[DATABASE]), stable_id)
                with self.assertRaisesRegex(ValueError, "same standalone storage"):
                    _ = verify_instance(
                        reader["different_target"],
                        {"format": 2, "database": DATABASE, "instance": stable_id},
                        None,
                    )
                self.assertIsNotNone(
                    reader[DATABASE].markers.find_one({"_id": "restart"})
                )
                with self.assertRaises(OperationFailure):
                    _ = reader[DATABASE].markers.insert_one({"_id": "denied"})
