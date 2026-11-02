import os
import re

from fastapi import HTTPException
from pymongo import AsyncMongoClient
from pymongo.errors import PyMongoError

client = None


def get_catalog_database():
    global client
    uri = os.getenv("MONGODB_URI")
    if not uri:
        raise HTTPException(503, "MongoDB catalog is not configured")
    if client is None:
        client = AsyncMongoClient(uri, serverSelectionTimeoutMS=5000)
    return client[os.getenv("MONGODB_DATABASE", "evhive")]


async def close_catalog():
    global client
    if client is not None:
        await client.close()
        client = None


async def catalog_categories():
    try:
        rows = await get_catalog_database().categories.find({}).sort("name", 1).to_list(length=None)
        return [{"id": row["_id"], **{key: value for key, value in row.items() if key != "_id"}} for row in rows]
    except PyMongoError as exc:
        raise HTTPException(503, "MongoDB catalog is unavailable") from exc


async def catalog_documents(product_ids):
    if not product_ids:
        return {}
    try:
        rows = await get_catalog_database().products.find({"_id": {"$in": product_ids}}).to_list(length=None)
        return {row["_id"]: row for row in rows}
    except PyMongoError as exc:
        raise HTTPException(503, "MongoDB catalog is unavailable") from exc


async def catalog_batches(category=None, search=None, featured=None):
    query = {}
    if category is not None:
        query["category"] = category
    if search is not None:
        query["name"] = {"$regex": re.escape(search), "$options": "i"}
    if featured is not None:
        query["featured"] = featured
    try:
        cursor = get_catalog_database().products.find(query).sort("_id", 1).batch_size(100)
        batch = []
        async for document in cursor:
            batch.append(document)
            if len(batch) == 100:
                yield batch
                batch = []
        if batch:
            yield batch
    except PyMongoError as exc:
        raise HTTPException(503, "MongoDB catalog is unavailable") from exc


def product_response(document, inventory):
    details = {key: value for key, value in document.items() if key not in ("_id", "id")}
    return {**details, **dict(inventory)}