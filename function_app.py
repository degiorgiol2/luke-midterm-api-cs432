import json
import logging
import os
import uuid
from datetime import date, datetime, timezone

import azure.functions as func
from azure.core.exceptions import ResourceNotFoundError
from azure.data.tables import TableClient
from azure.identity import DefaultAzureCredential
from azure.keyvault.secrets import SecretClient
from azure.monitor.opentelemetry import configure_azure_monitor
from opentelemetry import trace

APPINSIGHTS_CONN = os.environ.get("APPLICATIONINSIGHTS_CONNECTION_STRING")
if APPINSIGHTS_CONN:
    configure_azure_monitor(connection_string=APPINSIGHTS_CONN)

tracer = trace.get_tracer(__name__)
logger = logging.getLogger("tasks_api")

app = func.FunctionApp(http_auth_level=func.AuthLevel.ANONYMOUS)

_cached_api_key = None


def track_custom_event(name: str, attributes: dict | None = None) -> None:
    with tracer.start_as_current_span(name) as span:
        if attributes:
            for k, v in attributes.items():
                if v is not None:
                    span.set_attribute(k, v)
    logger.info("CustomEvent: %s | %s", name, json.dumps(attributes or {}))


def get_expected_api_key() -> str | None:
    global _cached_api_key
    if _cached_api_key:
        return _cached_api_key

    vault_url = os.environ.get("KEY_VAULT_URL")
    secret_name = os.environ.get("API_KEY_SECRET_NAME", "TaskApiKey")

    if vault_url:
        credential = DefaultAzureCredential()
        client = SecretClient(vault_url=vault_url, credential=credential)
        secret = client.get_secret(secret_name)
        _cached_api_key = secret.value
        return _cached_api_key

    _cached_api_key = os.environ.get("API_KEY")
    return _cached_api_key


def get_table_client() -> TableClient:
    connection_string = os.environ.get(
        "AzureWebJobsStorage", "UseDevelopmentStorage=true"
    )
    table_client = TableClient.from_connection_string(
        connection_string, table_name="tasks"
    )
    try:
        table_client.create_table()
    except Exception:
        pass
    return table_client


def make_response(data, status_code: int = 200) -> func.HttpResponse:
    return func.HttpResponse(
        json.dumps(data),
        status_code=status_code,
        mimetype="application/json",
    )


def authorized(req: func.HttpRequest) -> bool:
    expected_key = get_expected_api_key()
    provided_key = req.headers.get("x-api-key")
    return bool(expected_key) and provided_key == expected_key


def check_auth(req: func.HttpRequest) -> func.HttpResponse | None:
    if not authorized(req):
        logger.warning(
            "Rejected request to %s due to missing or invalid x-api-key", req.url
        )
        return make_response(
            {"error": "Unauthorized. Provide a valid x-api-key header."},
            401,
        )
    return None


def read_json(req: func.HttpRequest):
    try:
        return req.get_json()
    except (ValueError, TypeError):
        return None


def serialize_task(entity: dict) -> dict:
    return {
        "id": entity.get("RowKey"),
        "title": entity.get("title"),
        "priority": entity.get("priority"),
        "status": entity.get("status"),
        "dueDate": entity.get("dueDate"),
        "category": entity.get("category"),
        "notes": entity.get("notes"),
        "isLate": bool(entity.get("isLate", False)),
    }


def validate_task(data, creating: bool = True):
    if not isinstance(data, dict):
        return "Request body must be a JSON object."

    if creating and "id" in data:
        return "Do not provide an id. The server generates it."

    if not isinstance(data.get("title"), str) or not data["title"].strip():
        return "Title is required and must not be empty."

    if data.get("priority") not in ["low", "medium", "high"]:
        return "Priority must be low, medium, or high."

    if data.get("status") not in ["todo", "in-progress", "done", "completed"]:
        return "Status must be todo, in-progress, done, or completed."

    if "dueDate" in data and data["dueDate"] is not None:
        if not isinstance(data["dueDate"], str):
            return "dueDate must use YYYY-MM-DD format."
        try:
            if date.fromisoformat(data["dueDate"]).isoformat() != data["dueDate"]:
                return "dueDate must use YYYY-MM-DD format."
        except ValueError:
            return "dueDate must use YYYY-MM-DD format."

    for field in ["category", "notes"]:
        if field in data and data[field] is not None:
            if not isinstance(data[field], str):
                return f"{field} must be a string."

    return None


@app.route(route="tasks", methods=["GET"])
def get_tasks(req: func.HttpRequest) -> func.HttpResponse:
    auth_error = check_auth(req)
    if auth_error:
        return auth_error

    table_client = get_table_client()
    tasks = [serialize_task(entity) for entity in table_client.list_entities()]
    return make_response(tasks)


@app.route(route="tasks/{task_id}", methods=["GET"])
def get_task_by_id(req: func.HttpRequest) -> func.HttpResponse:
    auth_error = check_auth(req)
    if auth_error:
        return auth_error

    task_id = req.route_params.get("task_id")
    table_client = get_table_client()

    try:
        entity = table_client.get_entity(partition_key="Task", row_key=task_id)
    except ResourceNotFoundError:
        return make_response({"error": "Task not found."}, 404)

    return make_response(serialize_task(entity))


@app.route(route="tasks", methods=["POST"])
def create_task(req: func.HttpRequest) -> func.HttpResponse:
    auth_error = check_auth(req)
    if auth_error:
        return auth_error

    data = read_json(req)
    error = validate_task(data, creating=True)
    if error:
        return make_response({"error": error}, 400)

    task_id = str(uuid.uuid4())
    entity = {
        "PartitionKey": "Task",
        "RowKey": task_id,
        "title": data["title"].strip(),
        "priority": data["priority"],
        "status": data["status"],
        "dueDate": data.get("dueDate"),
        "category": data.get("category"),
        "notes": data.get("notes"),
        "isLate": False,
    }

    table_client = get_table_client()
    table_client.create_entity(entity)
    logger.info("Created task %s", task_id)
    return make_response(serialize_task(entity), 201)


@app.route(route="tasks/{task_id}", methods=["PUT"])
def update_task(req: func.HttpRequest) -> func.HttpResponse:
    auth_error = check_auth(req)
    if auth_error:
        return auth_error

    task_id = req.route_params.get("task_id")
    table_client = get_table_client()

    try:
        existing = table_client.get_entity(partition_key="Task", row_key=task_id)
    except ResourceNotFoundError:
        return make_response({"error": "Task not found."}, 404)

    data = read_json(req)
    error = validate_task(data, creating=False)
    if error:
        return make_response({"error": error}, 400)

    updated_entity = {
        "PartitionKey": "Task",
        "RowKey": task_id,
        "title": data["title"].strip(),
        "priority": data["priority"],
        "status": data["status"],
        "dueDate": data.get("dueDate"),
        "category": data.get("category"),
        "notes": data.get("notes"),
        "isLate": bool(data.get("isLate", existing.get("isLate", False))),
    }

    table_client.update_entity(updated_entity, mode="replace")
    logger.info("Updated task %s", task_id)
    return make_response(serialize_task(updated_entity), 200)


@app.route(route="tasks/{task_id}", methods=["DELETE"])
def delete_task(req: func.HttpRequest) -> func.HttpResponse:
    auth_error = check_auth(req)
    if auth_error:
        return auth_error

    task_id = req.route_params.get("task_id")
    table_client = get_table_client()

    try:
        entity = table_client.get_entity(partition_key="Task", row_key=task_id)
    except ResourceNotFoundError:
        return make_response({"error": "Task not found."}, 404)

    table_client.delete_entity(partition_key="Task", row_key=task_id)
    deleted_task = serialize_task(entity)
    logger.info("Deleted task %s", task_id)

    return make_response(
        {
            "message": "Task deleted successfully.",
            "task": deleted_task,
        }
    )


@app.route(route="tasks/validate", methods=["PATCH"])
def validate_tasks(req: func.HttpRequest) -> func.HttpResponse:
    auth_error = check_auth(req)
    if auth_error:
        return auth_error

    today = date.today()
    run_timestamp = datetime.now(timezone.utc).isoformat()
    table_client = get_table_client()

    evaluated_count = 0
    updated_count = 0

    for entity in table_client.list_entities():
        evaluated_count += 1
        due_str = entity.get("dueDate")
        status = (entity.get("status") or "").lower()
        current_is_late = bool(entity.get("isLate", False))

        is_overdue = False
        if due_str:
            try:
                is_overdue = date.fromisoformat(due_str) < today
            except ValueError:
                is_overdue = False

        should_be_late = is_overdue and status not in {"done", "completed"}

        if should_be_late and not current_is_late:
            entity["isLate"] = True
            table_client.update_entity(entity, mode="replace")
            updated_count += 1
            track_custom_event(
                "LateTaskFlagged",
                {
                    "task_id": entity.get("RowKey"),
                    "due_date": due_str,
                    "status": status,
                },
            )

    track_custom_event(
        "ValidationTriggered",
        {
            "evaluated_count": evaluated_count,
            "updated_count": updated_count,
            "timestamp": run_timestamp,
        },
    )

    return make_response(
        {
            "updatedCount": updated_count,
            "timestamp": run_timestamp,
        },
        200,
    )