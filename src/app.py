import hmac
import json
import math
import os
import time
from decimal import Decimal, ROUND_HALF_UP, localcontext

import boto3
from botocore.exceptions import BotoCoreError, ClientError
from flask import Flask, jsonify, request

APP_NAME = "Procesor CSV"
APP_VERSION = "0.1.0"
MAX_DATASET_ROWS = 750
AGGREGATE_OPERATIONS = {"sum", "avg", "min", "max", "count"}
NUMERIC_AGGREGATE_OPERATIONS = {"sum", "avg"}

STARTED_AT = time.monotonic()

app = Flask(__name__)


class StorageError(Exception):
    """Raised when persisted application state cannot be read or written."""


class R2Storage:
    OBJECT_KEY = "state.json"

    def __init__(self, client, bucket):
        self.client = client
        self.bucket = bucket

    @classmethod
    def from_environment(cls):
        settings = {
            "S3_ENDPOINT": os.getenv("S3_ENDPOINT", "").strip(),
            "S3_BUCKET": os.getenv("S3_BUCKET", "").strip(),
            "S3_ACCESS_KEY": os.getenv("S3_ACCESS_KEY", "").strip(),
            "S3_SECRET_KEY": os.getenv("S3_SECRET_KEY", "").strip(),
        }
        if not any(settings.values()):
            return None

        missing = [name for name, value in settings.items() if not value]
        if missing:
            raise RuntimeError(
                "Missing required R2 environment variables: " + ", ".join(missing)
            )

        client = boto3.client(
            "s3",
            endpoint_url=settings["S3_ENDPOINT"],
            aws_access_key_id=settings["S3_ACCESS_KEY"],
            aws_secret_access_key=settings["S3_SECRET_KEY"],
            region_name="auto",
        )
        return cls(client, settings["S3_BUCKET"])

    def load(self):
        try:
            response = self.client.get_object(
                Bucket=self.bucket,
                Key=self.OBJECT_KEY,
            )
        except ClientError as error:
            code = error.response.get("Error", {}).get("Code")
            if code == "NoSuchKey":
                return None
            raise StorageError("Could not read application state from R2") from error
        except BotoCoreError as error:
            raise StorageError("Could not read application state from R2") from error

        body = response.get("Body")
        if body is None:
            raise StorageError("R2 returned an empty application state object")
        try:
            state = json.loads(body.read())
        except (json.JSONDecodeError, UnicodeDecodeError, TypeError) as error:
            raise StorageError("Application state in R2 is not valid JSON") from error
        finally:
            body.close()

        return state

    def save(self, state):
        try:
            body = json.dumps(state, ensure_ascii=False).encode("utf-8")
            self.client.put_object(
                Bucket=self.bucket,
                Key=self.OBJECT_KEY,
                Body=body,
                ContentType="application/json",
            )
        except (BotoCoreError, ClientError, TypeError, ValueError) as error:
            raise StorageError("Could not save application state to R2") from error


class Store:
    def __init__(self, storage=None):
        self._storage = storage
        self.next_id = 1
        self.datasets = {}
        if self._storage is not None:
            state = self._storage.load()
            if state is not None:
                self._restore(state)

    def reset(self) -> None:
        self._save_and_replace(1, {})

    def add_dataset(self, dataset):
        if dataset["id"] != self.next_id:
            raise ValueError("dataset id does not match the next available id")
        datasets = dict(self.datasets)
        datasets[dataset["id"]] = dataset
        self._save_and_replace(self.next_id + 1, datasets)

    def delete_dataset(self, dataset_id):
        datasets = dict(self.datasets)
        del datasets[dataset_id]
        self._save_and_replace(self.next_id, datasets)

    def _save_and_replace(self, next_id, datasets):
        if self._storage is not None:
            self._storage.save({"next_id": next_id, "datasets": datasets})
        self.next_id = next_id
        self.datasets = datasets

    def _restore(self, state):
        if not isinstance(state, dict):
            raise StorageError("Application state in R2 has an invalid structure")

        next_id = state.get("next_id")
        datasets = state.get("datasets")
        if type(next_id) is not int or next_id < 1 or not isinstance(datasets, dict):
            raise StorageError("Application state in R2 has an invalid structure")

        restored_datasets = {}
        for raw_id, dataset in datasets.items():
            try:
                dataset_id = int(raw_id)
            except (TypeError, ValueError) as error:
                raise StorageError("Application state in R2 has an invalid dataset id") from error

            if (
                dataset_id < 1
                or not isinstance(dataset, dict)
                or dataset.get("id") != dataset_id
                or not isinstance(dataset.get("name"), str)
                or not isinstance(dataset.get("columns"), list)
                or not all(isinstance(column, str) for column in dataset["columns"])
                or not isinstance(dataset.get("rows"), list)
                or not all(
                    isinstance(row, dict)
                    and all(
                        isinstance(column, str) and isinstance(value, str)
                        for column, value in row.items()
                    )
                    for row in dataset["rows"]
                )
            ):
                raise StorageError("Application state in R2 has an invalid dataset")
            restored_datasets[dataset_id] = dataset

        if restored_datasets and next_id <= max(restored_datasets):
            raise StorageError("Application state in R2 has an invalid next id")
        self.next_id = next_id
        self.datasets = restored_datasets


store = Store(storage=R2Storage.from_environment())


def storage_unavailable_response():
    app.logger.exception("Failed to persist application state in R2")
    return jsonify(
        error="storage",
        message="persistent storage is unavailable",
    ), 503


def admin_credentials_valid():
    expected_user = os.getenv("ADMIN_USER")
    expected_password = os.getenv("ADMIN_PASSWORD")
    authorization = request.authorization
    if (
        not expected_user
        or not expected_password
        or authorization is None
        or authorization.type.lower() != "basic"
    ):
        return False

    supplied_user = authorization.username or ""
    supplied_password = authorization.password or ""
    user_matches = hmac.compare_digest(
        supplied_user.encode("utf-8"), expected_user.encode("utf-8")
    )
    password_matches = hmac.compare_digest(
        supplied_password.encode("utf-8"), expected_password.encode("utf-8")
    )
    return user_matches and password_matches


def numeric_value(value):
    try:
        number = float(value)
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def column_type(dataset, column):
    values = [row[column] for row in dataset["rows"]]
    if values and all(numeric_value(value) is not None for value in values):
        return "numeric"
    return "text"


def get_dataset(dataset_id):
    dataset = store.datasets.get(dataset_id)
    if dataset is None:
        return None, (jsonify(error="not_found", message="dataset does not exist"), 404)
    return dataset, None


def filter_rows(dataset, rows, filter_expression):
    if filter_expression is None:
        return rows, None
    if ":" not in filter_expression:
        return None, (jsonify(error="validation", message="filter must use the column:value format"), 400)

    filter_column, filter_value = filter_expression.split(":", 1)
    if filter_column not in dataset["columns"]:
        return None, (jsonify(error="validation", message="filter column does not exist"), 400)

    return [row for row in rows if row[filter_column] == filter_value], None


def sort_rows(dataset, rows, sort_column, direction):
    if direction not in {"asc", "desc"}:
        return None, (jsonify(error="validation", message="dir must be asc or desc"), 400)
    if sort_column is None:
        return rows, None
    if sort_column not in dataset["columns"]:
        return None, (jsonify(error="validation", message="sort column does not exist"), 400)

    if column_type(dataset, sort_column) == "numeric":
        sort_key = lambda row: float(row[sort_column])
    else:
        sort_key = lambda row: row[sort_column].casefold()
    return sorted(rows, key=sort_key, reverse=direction == "desc"), None


def nonempty_column_values(dataset, column):
    return [row[column] for row in dataset["rows"] if row[column].strip()]


def aggregate_numeric_values(values, operation):
    numbers = [Decimal(value) for value in values]
    max_adjusted = max(number.adjusted() for number in numbers)
    min_exponent = min(number.as_tuple().exponent for number in numbers)

    with localcontext() as context:
        context.prec = max(
            context.prec,
            max_adjusted - min_exponent + len(str(len(numbers))) + 2,
            max_adjusted + 3,
        )
        if operation == "sum":
            result = sum(numbers)
        elif operation == "avg":
            result = sum(numbers) / len(numbers)
        elif operation == "min":
            result = min(numbers)
        else:
            result = max(numbers)

        result = result.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    return float(result)


def aggregate_text_values(values, operation):
    if operation == "min":
        return min(values, key=str.casefold)
    return max(values, key=str.casefold)


def calculate_aggregate(dataset, column, operation):
    values = nonempty_column_values(dataset, column)
    if operation == "count":
        return len(values), None
    if not values:
        return None, "cannot aggregate an empty column"

    is_numeric = column_type(dataset, column) == "numeric"
    if operation in NUMERIC_AGGREGATE_OPERATIONS and not is_numeric:
        return None, "numeric operations require a numeric column"

    if is_numeric:
        try:
            result = aggregate_numeric_values(values, operation)
        except OverflowError:
            return None, "aggregate result is outside the supported numeric range"
        if not math.isfinite(result):
            return None, "aggregate result is outside the supported numeric range"
        return result, None

    return aggregate_text_values(values, operation), None


@app.get("/health")
def health():
    return jsonify(
        status="ok",
        uptime_seconds=int(time.monotonic() - STARTED_AT),
    )


@app.get("/version")
def version():
    return jsonify(
        app=APP_NAME,
        version=APP_VERSION,
        commit=os.getenv("APP_COMMIT", "dev"),
        built_at=os.getenv("APP_BUILT_AT", "unknown"),
    )


@app.get("/admin/stats")
def admin_stats():
    if not admin_credentials_valid():
        return jsonify(
            error="unauthorized",
            message="valid credentials are required",
        ), 401, {"WWW-Authenticate": 'Basic realm="admin"'}

    datasets = list(store.datasets.values())
    return jsonify(
        datasets=len(datasets),
        columns=sum(len(dataset["columns"]) for dataset in datasets),
        rows=sum(len(dataset["rows"]) for dataset in datasets),
    )


@app.post("/reset")
def reset():
    try:
        store.reset()
    except StorageError:
        return storage_unavailable_response()
    return "", 204


@app.post("/datasets")
def create_dataset():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="validation", message="expected a JSON object"), 400

    name = payload.get("name")
    content = payload.get("content")
    if not isinstance(name, str) or not name.strip():
        return jsonify(error="validation", message="name must be a non-empty string"), 400
    if not isinstance(content, str) or not content.strip():
        return jsonify(error="validation", message="content must be a non-empty CSV string"), 400

    lines = content.splitlines()
    if not lines:
        return jsonify(error="validation", message="CSV must contain a valid header row"), 400

    headers = lines[0].split(",")
    if any(not header.strip() for header in headers):
        return jsonify(error="validation", message="CSV must have non-empty column names in its first row"), 400
    if len(headers) != len(set(headers)):
        return jsonify(error="validation", message="CSV column names must be unique"), 400

    rows = []
    for row_number, line in enumerate(lines[1:], start=2):
        values = line.split(",")
        if len(values) != len(headers):
            return jsonify(
                error="validation",
                message=f"row {row_number} has {len(values)} fields; expected {len(headers)}",
            ), 400
        rows.append(dict(zip(headers, values)))

    if len(lines) > MAX_DATASET_ROWS:
        return jsonify(
            error="conflict",
            message=f"dataset cannot contain more than {MAX_DATASET_ROWS} rows including the header",
        ), 409

    dataset_id = store.next_id
    try:
        store.add_dataset(
            {
                "id": dataset_id,
                "name": name.strip(),
                "columns": headers,
                "rows": rows,
            }
        )
    except StorageError:
        return storage_unavailable_response()
    return jsonify(id=dataset_id, name=name.strip()), 201


@app.get("/datasets/<int:dataset_id>/columns")
def list_columns(dataset_id):
    dataset, error = get_dataset(dataset_id)
    if error:
        return error

    return jsonify(
        [
            {"name": column, "type": column_type(dataset, column)}
            for column in dataset["columns"]
        ]
    )


@app.get("/datasets/<int:dataset_id>/rows")
def list_rows(dataset_id):
    dataset, error = get_dataset(dataset_id)
    if error:
        return error

    rows, error = filter_rows(dataset, dataset["rows"], request.args.get("filter"))
    if error:
        return error

    rows, error = sort_rows(
        dataset,
        rows,
        request.args.get("sort"),
        request.args.get("dir", "asc"),
    )
    if error:
        return error

    return jsonify(rows=rows)


@app.get("/datasets/<int:dataset_id>/aggregate")
def aggregate_dataset(dataset_id):
    dataset, error = get_dataset(dataset_id)
    if error:
        return error

    column = request.args.get("column")
    operation = request.args.get("op")
    if not column or not operation:
        return jsonify(error="validation", message="column and op are required"), 400
    if column not in dataset["columns"]:
        return jsonify(error="validation", message="column does not exist"), 400
    if operation not in AGGREGATE_OPERATIONS:
        return jsonify(error="validation", message="op must be sum, avg, min, max or count"), 400

    result, error = calculate_aggregate(dataset, column, operation)
    if error:
        return jsonify(error="validation", message=error), 400

    return jsonify(column=column, op=operation, value=result)


@app.delete("/datasets/<int:dataset_id>")
def delete_dataset(dataset_id):
    dataset, error = get_dataset(dataset_id)
    if error:
        return error

    try:
        store.delete_dataset(dataset_id)
    except StorageError:
        return storage_unavailable_response()
    return "", 204


@app.get("/")
def home():
    commit = os.getenv("APP_COMMIT", "dev")
    return f"""<!DOCTYPE html>
<html lang="ro"><head><meta charset="utf-8"><title>{APP_NAME}</title></head>
<body>
<h1>{APP_NAME}</h1>
<p>Autor: BEUKA ILEANA, grupa 1.1</p>
<p>Tema: 8</p>
<p>Versiune: {APP_VERSION}, commit {commit}</p>
</body></html>"""


@app.errorhandler(404)
def not_found(_):
    return jsonify(error="not_found", message="route does not exist"), 404


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8080)
