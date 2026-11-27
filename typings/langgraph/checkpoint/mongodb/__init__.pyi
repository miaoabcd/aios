"""MongoDB saver constructor used with langgraph-checkpoint-mongodb 0.4.0."""

from langgraph.checkpoint.base import BaseCheckpointSaver
from pymongo import MongoClient

class MongoDBSaver(BaseCheckpointSaver[int]):
    def __init__(self, client: MongoClient[dict[str, object]], db_name: str = ...) -> None: ...
