from fastapi import APIRouter, HTTPException, Depends, UploadFile, File, Form, Query, Response, status
from fastapi.responses import StreamingResponse
from gridfs import GridFSBucket
from gridfs.errors import NoFile
from pydantic import BaseModel, Field, ValidationError
from datetime import date, datetime, time, timedelta
from calendar import monthrange
from io import BytesIO, StringIO
from math import isfinite
from mimetypes import guess_type
from typing import List, Literal, Optional
import csv
import os
import re
import tempfile
from starlette.concurrency import run_in_threadpool
from pymongo.errors import PyMongoError
from routes.users import get_current_user
from utils.db import (
    insert_expense,
    insert_transaction,
    get_collection_expense,
    get_collection_transactions,
    get_collection_users,
    delete_expense,
    get_user_by_id,
    get_db
)
from services.preprocessor import process_receipt
from services.budget_notifications import (
    capture_monthly_spend,
    evaluate_budget_thresholds,
    month_bounds,
)

# Router setup
router = APIRouter(prefix="/expenses", tags=["expenses"])
ALLOWED_RECEIPT_EXTENSIONS = {".png", ".jpg", ".jpeg", ".pdf", ".txt"}
MAX_RECEIPT_BYTES = 10 * 1024 * 1024
RECEIPT_BUCKET_NAME = "expense_receipts"


# Pydantic models
class ExpenseCreate(BaseModel):
    title: str = Field(min_length=1)
    category: str = Field(min_length=1)
    amount: float = Field(gt=0, allow_inf_nan=False)
    description: str = Field(min_length=1)
    merchant: Optional[str] = Field(default=None, max_length=120)
    payment_method: Optional[str] = Field(default=None, max_length=60)
    tags: List[str] = Field(default_factory=list, max_length=20)
    notes: Optional[str] = Field(default=None, max_length=1000)


class ExpenseUpdate(BaseModel):
    title: Optional[str] = Field(default=None, min_length=1)
    category: Optional[str] = Field(default=None, min_length=1)
    amount: Optional[float] = Field(default=None, gt=0, allow_inf_nan=False)
    description: Optional[str] = Field(default=None, min_length=1)
    created_at: Optional[datetime] = None
    merchant: Optional[str] = Field(default=None, max_length=120)
    payment_method: Optional[str] = Field(default=None, max_length=60)
    tags: Optional[List[str]] = Field(default=None, max_length=20)
    notes: Optional[str] = Field(default=None, max_length=1000)


class TransactionCreate(BaseModel):
    expense_id: str
    category: str
    amount: float
    description: str


class ExpenseResponse(BaseModel):
    id: str
    title: str
    category: str
    amount: float
    description: str
    created_at: datetime
    user_id: str
    merchant: Optional[str] = None
    payment_method: Optional[str] = None
    tags: List[str] = Field(default_factory=list)
    notes: Optional[str] = None
    receipt_id: Optional[str] = None
    recurring_template_id: Optional[str] = None


class TransactionResponse(BaseModel):
    id: str
    user_id: str
    expense_id: str
    category: str
    amount: float
    description: str
    created_at: datetime


class ExpenseSummaryResponse(BaseModel):
    total_amount: float
    expense_count: int


class ExpenseFacetsResponse(BaseModel):
    categories: List[str]
    payment_methods: List[str]
    tags: List[str]


class RecurringTemplateCreate(BaseModel):
    title: str = Field(min_length=1, max_length=120)
    category: str = Field(min_length=1, max_length=60)
    amount: float = Field(gt=0, allow_inf_nan=False)
    description: str = Field(min_length=1, max_length=500)
    frequency: Literal["weekly", "monthly", "yearly"]
    start_date: date


class RecurringTemplateResponse(BaseModel):
    id: str
    title: str
    category: str
    amount: float
    description: str
    frequency: Literal["weekly", "monthly", "yearly"]
    start_date: date
    next_due_date: date
    created_at: datetime


class BulkExpenseUpdateRequest(BaseModel):
    ids: List[str] = Field(min_length=1, max_length=100)
    category: Optional[str] = Field(default=None, max_length=60)
    add_tags: List[str] = Field(default_factory=list, max_length=20)
    remove_tags: List[str] = Field(default_factory=list, max_length=20)


class BulkExpenseDeleteRequest(BaseModel):
    ids: List[str] = Field(min_length=1, max_length=100)


class BulkExpenseResult(BaseModel):
    succeeded_ids: List[str]
    failed_ids: List[str]


class ExpenseImportRecord(BaseModel):
    title: str = Field(min_length=1, max_length=120)
    category: str = Field(min_length=1, max_length=60)
    amount: float = Field(gt=0, allow_inf_nan=False)
    description: str = Field(min_length=1, max_length=500)
    date: date
    merchant: Optional[str] = Field(default=None, max_length=120)
    payment_method: Optional[str] = Field(default=None, max_length=60)
    tags: List[str] = Field(default_factory=list, max_length=20)
    notes: Optional[str] = Field(default=None, max_length=1000)


class ExpenseImportConfirm(BaseModel):
    rows: List[ExpenseImportRecord] = Field(min_length=1, max_length=1000)
    include_duplicates: bool = False


class ExpenseImportResult(BaseModel):
    imported_count: int
    skipped_duplicates: int
    failed_count: int
    errors: List[str]


def normalize_expense_data(data: dict) -> dict:
    """Normalize optional text and tag metadata before persisting an expense."""
    for field in ("merchant", "payment_method", "notes"):
        if field in data:
            value = data[field]
            data[field] = value.strip() if isinstance(value, str) and value.strip() else None
    if "tags" in data:
        tags = data["tags"] or []
        if any(not isinstance(tag, str) or len(tag.strip()) > 40 for tag in tags):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Tags must be text values no longer than 40 characters"
            )
        data["tags"] = list(dict.fromkeys(tag.strip() for tag in tags if tag.strip()))
    return data


def find_potential_duplicates(
    collection,
    user_id: str,
    title: str,
    merchant: Optional[str],
    amount: float,
    occurred_at: datetime,
) -> list:
    day_start = datetime.combine(occurred_at.date(), time.min)
    next_day = day_start + timedelta(days=1)
    name_matches = []
    if merchant and merchant.strip():
        name_matches.append({
            "merchant": {"$regex": f"^{re.escape(merchant.strip())}$", "$options": "i"}
        })
    name_matches.append({
        "title": {"$regex": f"^{re.escape(title.strip())}$", "$options": "i"}
    })
    return list(collection.find({
        "user_id": user_id,
        "amount": {"$gte": amount - 0.01, "$lte": amount + 0.01},
        "created_at": {"$gte": day_start, "$lt": next_day},
        "$or": name_matches,
    }).limit(10))


def _expense_signature(record: dict) -> tuple:
    name = (record.get("merchant") or record.get("title") or "").strip().casefold()
    return (
        record.get("date") or record.get("created_at").date().isoformat(),
        round(float(record["amount"]), 2),
        name,
    )


def _parse_import_date(value: str) -> date:
    normalized = value.strip()
    try:
        return date.fromisoformat(normalized)
    except ValueError:
        return datetime.fromisoformat(normalized.replace("Z", "+00:00")).date()


def _safe_csv_text(value: object) -> str:
    text = "" if value is None else str(value)
    if text.startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + text
    return text


def build_expense_filter(
    user_id: str,
    search: Optional[str] = None,
    category: Optional[str] = None,
    payment_method: Optional[str] = None,
    tag: Optional[str] = None,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    merchant: Optional[str] = None,
) -> dict:
    """Build a safely escaped, user-scoped filter for expense queries."""
    query = {"user_id": user_id}
    if search and search.strip():
        pattern = re.escape(search.strip())
        query["$or"] = [
            {"title": {"$regex": pattern, "$options": "i"}},
            {"description": {"$regex": pattern, "$options": "i"}},
            {"category": {"$regex": pattern, "$options": "i"}},
            {"merchant": {"$regex": pattern, "$options": "i"}},
            {"payment_method": {"$regex": pattern, "$options": "i"}},
            {"tags": {"$regex": pattern, "$options": "i"}},
            {"notes": {"$regex": pattern, "$options": "i"}},
        ]
    if category:
        query["category"] = category
    if merchant and merchant.strip():
        query["merchant"] = {
            "$regex": f"^{re.escape(merchant.strip())}$",
            "$options": "i",
        }
    if payment_method:
        query["payment_method"] = payment_method
    if tag:
        query["tags"] = tag
    created_at = {}
    if start_date:
        created_at["$gte"] = datetime.combine(start_date, time.min)
    if end_date:
        created_at["$lt"] = datetime.combine(end_date + timedelta(days=1), time.min)
    if start_date and end_date and start_date > end_date:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Start date must be on or before end date"
        )
    if created_at:
        query["created_at"] = created_at
    return query


def _validate_receipt(file: UploadFile) -> str:
    extension = os.path.splitext(file.filename or "")[1].lower()
    if extension not in ALLOWED_RECEIPT_EXTENSIONS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported receipt format. Allowed: {', '.join(sorted(ALLOWED_RECEIPT_EXTENSIONS))}"
        )
    return extension


def _validate_receipt_result(result: dict) -> dict:
    expense_data = result.get("expenses")
    if not isinstance(expense_data, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No expense data found in processed receipt"
        )
    title = expense_data.get("title")
    category = expense_data.get("category")
    description = expense_data.get("description")
    amount = expense_data.get("amount")
    if (
        not all(isinstance(value, str) and value.strip() for value in (title, category, description))
        or isinstance(amount, bool)
        or not isinstance(amount, (int, float))
        or not isfinite(amount)
        or amount <= 0
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Receipt did not contain valid expense details and a total amount"
        )
    return {
        "title": title.strip(),
        "category": category.strip(),
        "description": description.strip(),
        "amount": float(amount),
        "merchant": expense_data.get("merchant"),
        "payment_method": expense_data.get("payment_method"),
        "tags": expense_data.get("tags") if isinstance(expense_data.get("tags"), list) else [],
        "notes": expense_data.get("notes"),
    }


async def _process_receipt_file(file: UploadFile) -> tuple[dict, bytes]:
    extension = _validate_receipt(file)
    content = await file.read(MAX_RECEIPT_BYTES + 1)
    if len(content) > MAX_RECEIPT_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="Receipt files must be 10 MB or smaller"
        )
    if not content:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Receipt file is empty"
        )
    temp_file_path = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=extension) as temp_file:
            temp_file.write(content)
            temp_file_path = temp_file.name
        result = await run_in_threadpool(process_receipt, temp_file_path)
    finally:
        if temp_file_path:
            try:
                os.unlink(temp_file_path)
            except FileNotFoundError:
                pass
    if "error" in result:
        raise HTTPException(
            status_code=result.get("http_status", status.HTTP_400_BAD_REQUEST),
            detail=f"Failed to process receipt: {result['error']}"
        )
    return _validate_receipt_result(result), content


# Utility functions
def convert_expense_to_response(expense_doc: dict) -> ExpenseResponse:
    """Convert MongoDB expense document to ExpenseResponse model."""
    return ExpenseResponse(
        id=str(expense_doc["_id"]),
        title=expense_doc["title"],
        category=expense_doc["category"],
        amount=expense_doc["amount"],
        description=expense_doc["description"],
        created_at=expense_doc["created_at"],
        user_id=expense_doc["user_id"],
        merchant=expense_doc.get("merchant"),
        payment_method=expense_doc.get("payment_method"),
        tags=expense_doc.get("tags") or [],
        notes=expense_doc.get("notes"),
        receipt_id=expense_doc.get("receipt_id"),
        recurring_template_id=expense_doc.get("recurring_template_id"),
    )


def convert_transaction_to_response(transaction_doc: dict) -> TransactionResponse:
    """Convert MongoDB transaction document to TransactionResponse model."""
    return TransactionResponse(
        id=str(transaction_doc["_id"]),
        user_id=transaction_doc["user_id"],
        expense_id=transaction_doc["expense_id"],
        category=transaction_doc["category"],
        amount=transaction_doc["amount"],
        description=transaction_doc["description"],
        created_at=transaction_doc["created_at"]
    )


def convert_recurring_template_to_response(template: dict) -> RecurringTemplateResponse:
    return RecurringTemplateResponse(
        id=str(template["_id"]),
        title=template["title"],
        category=template["category"],
        amount=template["amount"],
        description=template["description"],
        frequency=template["frequency"],
        start_date=template["start_date"],
        next_due_date=template["next_due_date"],
        created_at=template["created_at"],
    )


def advance_recurring_date(current_due: date, frequency: str, anchor_day: int) -> date:
    if frequency == "weekly":
        return current_due + timedelta(days=7)
    if frequency == "monthly":
        next_year = current_due.year + (current_due.month == 12)
        next_month = current_due.month % 12 + 1
        return date(next_year, next_month, min(anchor_day, monthrange(next_year, next_month)[1]))
    next_year = current_due.year + 1
    return date(next_year, current_due.month, min(anchor_day, monthrange(next_year, current_due.month)[1]))


# Routes
@router.post("/", response_model=ExpenseResponse, status_code=status.HTTP_201_CREATED)
async def create_expense(
    expense: ExpenseCreate,
    current_user: dict = Depends(get_current_user)
):
    """Create a new expense manually."""
    user_id = str(current_user["_id"])

    # Create expense document
    expense_doc = {
        "title": expense.title.strip(),
        "category": expense.category.strip(),
        "amount": expense.amount,
        "description": expense.description.strip(),
        "created_at": datetime.utcnow(),
        "user_id": user_id
    }
    optional_data = normalize_expense_data({
        "merchant": expense.merchant,
        "payment_method": expense.payment_method,
        "tags": expense.tags,
        "notes": expense.notes,
    })
    expense_doc.update({
        field: value
        for field, value in optional_data.items()
        if value is not None
    })
    if not expense_doc["title"] or not expense_doc["category"] or not expense_doc["description"]:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Title, category, and description cannot be blank"
        )

    previous_spend = capture_monthly_spend(user_id, expense_doc["created_at"])
    # Insert expense into database
    inserted_expense_id = insert_expense(expense_doc)
    if inserted_expense_id is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to create expense"
        )

    # Get the created expense to return
    expense_collection = get_collection_expense()
    if expense_collection is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database connection error"
        )

    created_expense = expense_collection.find_one({"_id": inserted_expense_id})

    if not created_expense:
        delete_expense(str(inserted_expense_id))
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to retrieve created expense"
        )

    transaction_doc = {
        "user_id": user_id,
        "expense_id": str(created_expense["_id"]),
        "category": expense.category,
        "amount": expense.amount,
        "description": expense.description,
        "created_at": expense_doc["created_at"]
    }
    if not insert_transaction(transaction_doc, update_total_spent=False):
        delete_expense(str(created_expense["_id"]))
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to create expense transaction"
        )

    evaluate_budget_thresholds(user_id, expense_doc["created_at"], previous_spend)
    return convert_expense_to_response(created_expense)


@router.post("/duplicates/check", response_model=List[ExpenseResponse])
async def check_expense_duplicates(
    expense: ExpenseCreate,
    current_user: dict = Depends(get_current_user),
):
    """Find likely same-day duplicates without changing any stored data."""
    collection = get_collection_expense()
    if collection is None:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Database connection error")
    matches = find_potential_duplicates(
        collection,
        str(current_user["_id"]),
        expense.title,
        expense.merchant,
        expense.amount,
        datetime.combine(date.today(), time.min),
    )
    return [convert_expense_to_response(item) for item in matches]


@router.post("/receipt/preview")
async def preview_expense_receipt(
    file: UploadFile = File(...),
    current_user: dict = Depends(get_current_user)
):
    """Extract a receipt draft without saving an expense or receipt file."""
    del current_user
    draft, _ = await _process_receipt_file(file)
    return draft


@router.post("/receipt/confirm", response_model=ExpenseResponse, status_code=status.HTTP_201_CREATED)
async def confirm_expense_receipt(
    file: UploadFile = File(...),
    title: str = Form(...),
    category: str = Form(...),
    amount: float = Form(...),
    description: str = Form(...),
    merchant: Optional[str] = Form(default=None),
    payment_method: Optional[str] = Form(default=None),
    tags: str = Form(default=""),
    notes: Optional[str] = Form(default=None),
    current_user: dict = Depends(get_current_user)
):
    """Save a user-reviewed receipt draft and securely associate its file."""
    extension = _validate_receipt(file)
    content = await file.read(MAX_RECEIPT_BYTES + 1)
    if len(content) > MAX_RECEIPT_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="Receipt files must be 10 MB or smaller"
        )
    if not content:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Receipt file is empty")

    try:
        expense_input = ExpenseCreate(
            title=title,
            category=category,
            amount=amount,
            description=description,
            merchant=merchant,
            payment_method=payment_method,
            tags=[tag for tag in tags.split(",") if tag.strip()],
            notes=notes,
        )
    except ValidationError as error:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=error.errors()
        ) from error

    database = get_db()
    if database is None:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Database connection error")

    user_id = str(current_user["_id"])
    expense_doc = {
        "title": expense_input.title.strip(),
        "category": expense_input.category.strip(),
        "amount": expense_input.amount,
        "description": expense_input.description.strip(),
        "created_at": datetime.utcnow(),
        "user_id": user_id,
    }
    expense_doc.update({
        field: value
        for field, value in normalize_expense_data({
            "merchant": expense_input.merchant,
            "payment_method": expense_input.payment_method,
            "tags": expense_input.tags,
            "notes": expense_input.notes,
        }).items()
        if value is not None
    })
    if not expense_doc["title"] or not expense_doc["category"] or not expense_doc["description"]:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Required fields cannot be blank")

    previous_spend = capture_monthly_spend(user_id, expense_doc["created_at"])
    inserted_id = insert_expense(expense_doc)
    if inserted_id is None:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to create expense")

    expense_collection = get_collection_expense()
    if expense_collection is None:
        delete_expense(str(inserted_id))
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Database connection error")
    bucket = GridFSBucket(database, bucket_name=RECEIPT_BUCKET_NAME)
    try:
        receipt_id = bucket.upload_from_stream(
            os.path.basename(file.filename or f"receipt{extension}"),
            BytesIO(content),
            metadata={"user_id": user_id, "expense_id": str(inserted_id)},
        )
    except PyMongoError as error:
        delete_expense(str(inserted_id))
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to store the receipt file"
        ) from error

    attach_result = expense_collection.update_one(
        {"_id": inserted_id, "user_id": user_id},
        {"$set": {"receipt_id": str(receipt_id)}}
    )
    if attach_result.matched_count == 0:
        bucket.delete(receipt_id)
        delete_expense(str(inserted_id))
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Could not associate receipt with the saved expense"
        )

    transaction_doc = {
        "user_id": user_id,
        "expense_id": str(inserted_id),
        "category": expense_doc["category"],
        "amount": expense_doc["amount"],
        "description": expense_doc["description"],
        "created_at": expense_doc["created_at"],
    }
    if not insert_transaction(transaction_doc, update_total_spent=False):
        bucket.delete(receipt_id)
        delete_expense(str(inserted_id))
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to create expense transaction"
        )

    created_expense = expense_collection.find_one({"_id": inserted_id, "user_id": user_id})
    if created_expense is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to retrieve saved expense"
        )
    evaluate_budget_thresholds(user_id, expense_doc["created_at"], previous_spend)
    return convert_expense_to_response(created_expense)


@router.post("/upload", response_model=dict, status_code=status.HTTP_201_CREATED)
async def create_expense_from_file(
    file: UploadFile = File(...),
    current_user: dict = Depends(get_current_user)
):
    """Create expense(s) by uploading and processing a receipt file."""
    user_id = str(current_user["_id"])

    # Validate file type
    allowed_extensions = {'.png', '.jpg', '.jpeg', '.pdf', '.txt'}
    file_extension = os.path.splitext(file.filename)[1].lower()

    if file_extension not in allowed_extensions:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"File type {file_extension} not supported. Allowed types: {', '.join(allowed_extensions)}"
        )

    # Save uploaded file temporarily
    with tempfile.NamedTemporaryFile(delete=False, suffix=file_extension) as temp_file:
        content = await file.read()
        temp_file.write(content)
        temp_file_path = temp_file.name

    try:
        # Process the receipt using the preprocessor service
        result = await run_in_threadpool(process_receipt, temp_file_path)

        if "error" in result:
            raise HTTPException(
                status_code=result.get("http_status", status.HTTP_400_BAD_REQUEST),
                detail=f"Failed to process receipt: {result['error']}"
            )

        # Extract expense data from result
        expense_data = result.get("expenses")
        if not isinstance(expense_data, dict):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="No expense data found in processed receipt"
            )

        title = expense_data.get("title")
        category = expense_data.get("category")
        description = expense_data.get("description")
        amount = expense_data.get("amount")
        if (
            not all(isinstance(value, str) and value.strip() for value in (title, category, description))
            or isinstance(amount, bool)
            or not isinstance(amount, (int, float))
            or not isfinite(amount)
            or amount <= 0
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Receipt did not contain valid expense details and a total amount"
            )

        # Create expense document
        expense_doc = {
            "title": title.strip(),
            "category": category.strip(),
            "amount": float(amount),
            "description": description.strip(),
            "created_at": datetime.utcnow(),
            "user_id": user_id
        }

        previous_spend = capture_monthly_spend(user_id, expense_doc["created_at"])
        # Insert expense into database
        inserted_expense_id = insert_expense(expense_doc)
        if inserted_expense_id is None:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to create expense from receipt"
            )

        expense_collection = get_collection_expense()
        created_expense = expense_collection.find_one({
            "_id": inserted_expense_id
        }) if expense_collection is not None else None
        if not created_expense:
            delete_expense(str(inserted_expense_id))
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to retrieve expense created from receipt"
            )

        transaction_doc = {
            "user_id": user_id,
            "expense_id": str(created_expense["_id"]),
            "category": expense_doc["category"],
            "amount": expense_doc["amount"],
            "description": expense_doc["description"],
            "created_at": expense_doc["created_at"]
        }

        if not insert_transaction(transaction_doc, update_total_spent=False):
            delete_expense(str(created_expense["_id"]))
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to create transaction from receipt"
            )

        evaluate_budget_thresholds(user_id, expense_doc["created_at"], previous_spend)
        return {
            "message": "Expense created successfully from receipt",
            "expense": convert_expense_to_response(created_expense),
            "processed_data": result
        }

    finally:
        try:
            os.unlink(temp_file_path)
        except FileNotFoundError:
            pass


@router.get("/", response_model=List[ExpenseResponse])
async def get_user_expenses(
    current_user: dict = Depends(get_current_user),
    limit: int = Query(default=50, ge=1, le=500),
    skip: int = Query(default=0, ge=0),
    search: Optional[str] = Query(default=None, max_length=100),
    category: Optional[str] = Query(default=None, max_length=60),
    payment_method: Optional[str] = Query(default=None, max_length=60),
    tag: Optional[str] = Query(default=None, max_length=40),
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    merchant: Optional[str] = Query(default=None, max_length=120),
    sort_by: Literal["newest", "oldest", "amount_desc", "amount_asc"] = "newest",
):
    """Get the current user's expenses with optional filtering and pagination."""
    user_id = str(current_user["_id"])

    expense_collection = get_collection_expense()
    if expense_collection is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database connection error"
        )

    query = build_expense_filter(
        user_id, search, category, payment_method, tag, start_date, end_date, merchant
    )
    sort_fields = {
        "newest": [("created_at", -1), ("_id", -1)],
        "oldest": [("created_at", 1), ("_id", 1)],
        "amount_desc": [("amount", -1), ("created_at", -1), ("_id", -1)],
        "amount_asc": [("amount", 1), ("created_at", -1), ("_id", -1)],
    }
    expenses_cursor = expense_collection.find(
        query
    ).sort(sort_fields[sort_by]).skip(skip).limit(limit)

    expenses = []
    for expense_doc in expenses_cursor:
        expenses.append(convert_expense_to_response(expense_doc))

    return expenses


@router.get("/{expense_id}/receipt")
async def download_expense_receipt(
    expense_id: str,
    current_user: dict = Depends(get_current_user)
):
    """Download a receipt only through its owning user's expense record."""
    from bson import ObjectId
    try:
        expense_query_id = ObjectId(expense_id)
    except Exception:
        expense_query_id = expense_id
    expense_collection = get_collection_expense()
    database = get_db()
    if expense_collection is None or database is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database connection error"
        )
    expense = expense_collection.find_one({
        "_id": expense_query_id,
        "user_id": str(current_user["_id"]),
    })
    if expense is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Expense not found")
    receipt_id = expense.get("receipt_id")
    if not receipt_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No receipt is attached to this expense")
    try:
        grid_file = GridFSBucket(database, bucket_name=RECEIPT_BUCKET_NAME).open_download_stream(
            ObjectId(receipt_id)
        )
    except (NoFile, ValueError):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Receipt file not found")
    metadata = grid_file.metadata or {}
    if (
        metadata.get("user_id") != str(current_user["_id"])
        or metadata.get("expense_id") != str(expense["_id"])
    ):
        grid_file.close()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Receipt file not found")

    filename = os.path.basename(grid_file.filename).replace('"', "")
    media_type = guess_type(filename)[0] or "application/octet-stream"

    def stream_file():
        try:
            while True:
                chunk = grid_file.read(64 * 1024)
                if not chunk:
                    break
                yield chunk
        finally:
            grid_file.close()

    return StreamingResponse(
        stream_file(),
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/categories", response_model=List[str])
async def get_user_expense_categories(
    current_user: dict = Depends(get_current_user)
):
    """Return only category values already used by the current user."""
    expense_collection = get_collection_expense()
    if expense_collection is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database connection error"
        )
    categories = expense_collection.distinct("category", {
        "user_id": str(current_user["_id"])
    })
    return sorted(category for category in categories if isinstance(category, str) and category.strip())


@router.get("/facets", response_model=ExpenseFacetsResponse)
async def get_user_expense_facets(
    current_user: dict = Depends(get_current_user)
):
    """Return distinct filters from the current user's expense data."""
    expense_collection = get_collection_expense()
    if expense_collection is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database connection error"
        )
    user_filter = {"user_id": str(current_user["_id"])}
    categories = expense_collection.distinct("category", user_filter)
    payment_methods = expense_collection.distinct("payment_method", user_filter)
    tags = expense_collection.distinct("tags", user_filter)
    return ExpenseFacetsResponse(
        categories=sorted(value for value in categories if isinstance(value, str) and value.strip()),
        payment_methods=sorted(value for value in payment_methods if isinstance(value, str) and value.strip()),
        tags=sorted(value for value in tags if isinstance(value, str) and value.strip()),
    )


@router.get("/summary", response_model=ExpenseSummaryResponse)
async def get_filtered_expense_summary(
    current_user: dict = Depends(get_current_user),
    search: Optional[str] = Query(default=None, max_length=100),
    category: Optional[str] = Query(default=None, max_length=60),
    payment_method: Optional[str] = Query(default=None, max_length=60),
    tag: Optional[str] = Query(default=None, max_length=40),
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    merchant: Optional[str] = Query(default=None, max_length=120),
):
    """Summarize all filtered expenses, independent of the current page."""
    expense_collection = get_collection_expense()
    if expense_collection is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database connection error"
        )
    query = build_expense_filter(
        str(current_user["_id"]), search, category, payment_method, tag, start_date, end_date, merchant
    )
    result = list(expense_collection.aggregate([
        {"$match": query},
        {"$group": {
            "_id": None,
            "total_amount": {"$sum": "$amount"},
            "expense_count": {"$sum": 1},
        }},
    ]))
    if not result:
        return ExpenseSummaryResponse(total_amount=0.0, expense_count=0)
    return ExpenseSummaryResponse(
        total_amount=float(result[0]["total_amount"]),
        expense_count=int(result[0]["expense_count"]),
    )


@router.put("/{expense_id}", response_model=ExpenseResponse)
async def update_user_expense(
    expense_id: str,
    expense_update: ExpenseUpdate,
    current_user: dict = Depends(get_current_user)
):
    """Update an expense owned by the current user and keep its totals in sync."""
    user_id = str(current_user["_id"])
    expense_collection = get_collection_expense()
    if expense_collection is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database connection error"
        )

    from bson import ObjectId
    try:
        expense_query_id = ObjectId(expense_id)
    except Exception:
        expense_query_id = expense_id

    expense_filter = {"_id": expense_query_id, "user_id": user_id}
    existing_expense = expense_collection.find_one(expense_filter)
    if existing_expense is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Expense not found"
        )

    updates = expense_update.model_dump(exclude_unset=True)
    if not updates:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="At least one expense field must be provided"
        )
    if "created_at" in updates and updates["created_at"] is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="created_at cannot be blank",
        )
    for field in ("title", "category", "description"):
        if field in updates:
            updates[field] = updates[field].strip()
            if not updates[field]:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"{field.capitalize()} cannot be blank"
                )
    optional_updates = normalize_expense_data({
        field: updates[field]
        for field in ("merchant", "payment_method", "tags", "notes")
        if field in updates
    })
    updates.update(optional_updates)

    periods_to_check = {}
    if "amount" in updates or "created_at" in updates:
        target_created_at = updates.get("created_at", existing_expense["created_at"])
        for period in (existing_expense["created_at"], target_created_at):
            period_start, _ = month_bounds(period)
            period_key = period_start.strftime("%Y-%m")
            if period_key not in periods_to_check:
                periods_to_check[period_key] = (
                    period,
                    capture_monthly_spend(user_id, period),
                )

    result = expense_collection.update_one(expense_filter, {"$set": updates})
    if result.matched_count == 0:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Expense not found"
        )

    updated_values = {**existing_expense, **updates}
    transaction_collection = get_collection_transactions()
    if transaction_collection is not None:
        transaction_collection.update_many(
            {"user_id": user_id, "expense_id": str(existing_expense["_id"])},
            {"$set": {
                "category": updated_values["category"],
                "amount": updated_values["amount"],
                "description": updated_values["description"],
            }}
        )

    amount_delta = updated_values["amount"] - existing_expense["amount"]
    if amount_delta:
        user_collection = get_collection_users()
        if user_collection is not None:
            user_collection.update_one(
                {"_id": current_user["_id"]},
                {"$inc": {"total_spent": amount_delta}}
            )

    updated_expense = expense_collection.find_one(expense_filter)
    if updated_expense is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to retrieve updated expense"
        )
    for period, previous_spend in periods_to_check.values():
        evaluate_budget_thresholds(user_id, period, previous_spend)
    return convert_expense_to_response(updated_expense)


@router.patch("/bulk", response_model=BulkExpenseResult)
async def bulk_update_expenses(
    request: BulkExpenseUpdateRequest,
    current_user: dict = Depends(get_current_user),
):
    """Apply selected category/tag edits only to expenses owned by the caller."""
    category = request.category.strip() if request.category else None
    if category == "":
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Category cannot be blank")
    add_tags = normalize_expense_data({"tags": request.add_tags})["tags"]
    remove_tags = set(normalize_expense_data({"tags": request.remove_tags})["tags"])
    if category is None and not add_tags and not remove_tags:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Choose a category or tag change")

    collection = get_collection_expense()
    if collection is None:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Database connection error")
    user_id = str(current_user["_id"])
    transactions = get_collection_transactions() if category else None
    succeeded = []
    failed = []
    for expense_id in dict.fromkeys(request.ids):
        from bson import ObjectId
        try:
            query_id = ObjectId(expense_id)
        except Exception:
            query_id = expense_id
        expense_filter = {"_id": query_id, "user_id": user_id}
        expense = collection.find_one(expense_filter)
        if expense is None:
            failed.append(expense_id)
            continue
        fields = {}
        if category is not None:
            fields["category"] = category
        if add_tags or remove_tags:
            tags = expense.get("tags") or []
            fields["tags"] = [
                tag for tag in dict.fromkeys(tags + add_tags)
                if tag not in remove_tags
            ]
        result = collection.update_one(expense_filter, {"$set": fields})
        if result.matched_count == 0:
            failed.append(expense_id)
            continue
        if category and transactions is not None:
            transactions.update_many(
                {"user_id": user_id, "expense_id": str(expense["_id"])},
                {"$set": {"category": category}},
            )
        succeeded.append(expense_id)
    return BulkExpenseResult(succeeded_ids=succeeded, failed_ids=failed)


@router.post("/bulk-delete", response_model=BulkExpenseResult)
async def bulk_delete_expenses(
    request: BulkExpenseDeleteRequest,
    current_user: dict = Depends(get_current_user),
):
    succeeded = []
    failed = []
    for expense_id in dict.fromkeys(request.ids):
        try:
            await delete_user_expense(expense_id, current_user=current_user)
            succeeded.append(expense_id)
        except HTTPException:
            failed.append(expense_id)
    return BulkExpenseResult(succeeded_ids=succeeded, failed_ids=failed)


@router.get("/export")
async def export_expenses_csv(
    current_user: dict = Depends(get_current_user),
    ids: Optional[List[str]] = Query(default=None),
    search: Optional[str] = Query(default=None, max_length=100),
    category: Optional[str] = Query(default=None, max_length=60),
    payment_method: Optional[str] = Query(default=None, max_length=60),
    tag: Optional[str] = Query(default=None, max_length=40),
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    merchant: Optional[str] = Query(default=None, max_length=120),
):
    """Export all matching owned expenses, or only the explicitly selected IDs."""
    collection = get_collection_expense()
    if collection is None:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Database connection error")
    query = build_expense_filter(
        str(current_user["_id"]),
        search,
        category,
        payment_method,
        tag,
        start_date,
        end_date,
        merchant,
    )
    if ids is not None:
        if not ids or len(ids) > 1000:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Select between 1 and 1000 expenses to export")
        from bson import ObjectId
        parsed_ids = []
        for expense_id in ids:
            try:
                parsed_ids.append(ObjectId(expense_id))
            except Exception:
                parsed_ids.append(expense_id)
        query["_id"] = {"$in": parsed_ids}

    output = StringIO()
    writer = csv.writer(output)
    writer.writerow([
        "title", "category", "amount", "description", "date",
        "merchant", "payment_method", "tags", "notes",
    ])
    for expense in collection.find(query).sort([("created_at", -1), ("_id", -1)]):
        writer.writerow([
            _safe_csv_text(expense.get("title")),
            _safe_csv_text(expense.get("category")),
            expense.get("amount", 0),
            _safe_csv_text(expense.get("description")),
            expense.get("created_at").isoformat() if expense.get("created_at") else "",
            _safe_csv_text(expense.get("merchant")),
            _safe_csv_text(expense.get("payment_method")),
            _safe_csv_text(", ".join(expense.get("tags") or [])),
            _safe_csv_text(expense.get("notes")),
        ])
    return Response(
        content=output.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="expenses.csv"'},
    )


@router.post("/import/preview")
async def preview_expenses_csv(
    file: UploadFile = File(...),
    current_user: dict = Depends(get_current_user),
):
    """Validate a CSV import and flag likely duplicates without writing rows."""
    if os.path.splitext(file.filename or "")[1].lower() != ".csv":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Choose a .csv file")
    content = await file.read(2 * 1024 * 1024 + 1)
    if len(content) > 2 * 1024 * 1024:
        raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail="CSV files must be 2 MB or smaller")
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="CSV must be UTF-8 encoded") from error
    try:
        reader = csv.DictReader(StringIO(text))
        fieldnames = {name.strip().lower() for name in (reader.fieldnames or []) if name}
        required = {"title", "category", "amount", "description", "date"}
        missing = sorted(required - fieldnames)
        if missing:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"CSV is missing required columns: {', '.join(missing)}",
            )
        if reader.fieldnames is None:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="CSV has no header row")
        normalized_reader = csv.DictReader(StringIO(text))
        headers = [name.strip().lower() if name else "" for name in (normalized_reader.fieldnames or [])]
        collection = get_collection_expense()
        if collection is None:
            raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Database connection error")
        user_id = str(current_user["_id"])
        rows = []
        signatures = set()
        for row_number, row in enumerate(normalized_reader, start=2):
            if row_number > 1001:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="CSV may contain at most 1000 data rows")
            values = {
                headers[index]: (row.get(original) or "").strip()
                for index, original in enumerate(normalized_reader.fieldnames or [])
            }
            if not any(values.values()):
                continue
            errors = []
            title = values.get("title", "")
            category = values.get("category", "")
            description = values.get("description", "")
            if not title:
                errors.append("Title is required")
            if not category:
                errors.append("Category is required")
            if not description:
                errors.append("Description is required")
            try:
                amount = float(values.get("amount", ""))
                if not isfinite(amount) or amount <= 0:
                    raise ValueError
            except ValueError:
                amount = None
                errors.append("Amount must be a finite number greater than zero")
            try:
                occurred_on = _parse_import_date(values.get("date", ""))
            except ValueError:
                occurred_on = None
                errors.append("Date must be an ISO date or datetime")

            data = {
                "title": title,
                "category": category,
                "amount": amount,
                "description": description,
                "date": occurred_on.isoformat() if occurred_on else values.get("date", ""),
                "merchant": values.get("merchant") or None,
                "payment_method": values.get("payment_method") or None,
                "tags": [tag.strip() for tag in values.get("tags", "").split(",") if tag.strip()],
                "notes": values.get("notes") or None,
            }
            duplicate = False
            if not errors and occurred_on is not None and amount is not None:
                record_for_duplicate = {**data, "date": occurred_on.isoformat()}
                signature = _expense_signature(record_for_duplicate)
                duplicate = signature in signatures or bool(find_potential_duplicates(
                    collection,
                    user_id,
                    title,
                    data["merchant"],
                    amount,
                    datetime.combine(occurred_on, time.min),
                ))
                signatures.add(signature)
            rows.append({
                "row_number": row_number,
                "data": data,
                "errors": errors,
                "possible_duplicate": duplicate,
            })
        return {
            "rows": rows,
            "valid_count": sum(not row["errors"] for row in rows),
            "invalid_count": sum(bool(row["errors"]) for row in rows),
            "duplicate_count": sum(row["possible_duplicate"] for row in rows),
        }
    except csv.Error as error:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Could not parse CSV file") from error


@router.post("/import/confirm", response_model=ExpenseImportResult)
async def confirm_expenses_csv_import(
    request: ExpenseImportConfirm,
    current_user: dict = Depends(get_current_user),
):
    collection = get_collection_expense()
    if collection is None:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Database connection error")
    user_id = str(current_user["_id"])
    imported = 0
    skipped_duplicates = 0
    failed = 0
    errors = []
    monthly_before = {}
    changed_periods = {}
    for row_number, record in enumerate(request.rows, start=1):
        payload = record.model_dump()
        payload["title"] = payload["title"].strip()
        payload["category"] = payload["category"].strip()
        payload["description"] = payload["description"].strip()
        if not payload["title"] or not payload["category"] or not payload["description"]:
            failed += 1
            errors.append(f"Row {row_number}: required text fields cannot be blank")
            continue
        occurred_at = datetime.combine(record.date, time.min)
        duplicates = find_potential_duplicates(
            collection, user_id, record.title, record.merchant, record.amount, occurred_at
        )
        if duplicates and not request.include_duplicates:
            skipped_duplicates += 1
            continue
        period_start, _ = month_bounds(occurred_at)
        period_key = period_start.strftime("%Y-%m")
        if period_key not in monthly_before:
            monthly_before[period_key] = (
                occurred_at,
                capture_monthly_spend(user_id, occurred_at),
            )

        expense_doc = {
            "title": payload["title"],
            "category": payload["category"],
            "amount": record.amount,
            "description": payload["description"],
            "created_at": occurred_at,
            "user_id": user_id,
        }
        expense_doc.update({
            field: value
            for field, value in normalize_expense_data({
                "merchant": record.merchant,
                "payment_method": record.payment_method,
                "tags": record.tags,
                "notes": record.notes,
            }).items()
            if value is not None
        })
        inserted_id = insert_expense(expense_doc)
        if inserted_id is None:
            failed += 1
            errors.append(f"Row {row_number}: expense could not be saved")
            continue
        transaction_ok = insert_transaction({
            "user_id": user_id,
            "expense_id": str(inserted_id),
            "category": expense_doc["category"],
            "amount": expense_doc["amount"],
            "description": expense_doc["description"],
            "created_at": occurred_at,
        }, update_total_spent=False)
        if not transaction_ok:
            delete_expense(str(inserted_id))
            failed += 1
            errors.append(f"Row {row_number}: transaction could not be saved")
            continue
        imported += 1
        changed_periods[period_key] = monthly_before[period_key]
    for period, previous_spend in changed_periods.values():
        evaluate_budget_thresholds(user_id, period, previous_spend)
    return ExpenseImportResult(
        imported_count=imported,
        skipped_duplicates=skipped_duplicates,
        failed_count=failed,
        errors=errors,
    )


@router.get("/transactions", response_model=List[TransactionResponse])
async def get_user_transactions(
    current_user: dict = Depends(get_current_user),
    limit: Optional[int] = 50,
    skip: Optional[int] = 0
):
    """Get all transactions for the current user."""
    user_id = str(current_user["_id"])

    transaction_collection = get_collection_transactions()
    if transaction_collection is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database connection error"
        )

    # Query user's transactions with pagination
    transactions_cursor = transaction_collection.find(
        {"user_id": user_id}
    ).sort("created_at", -1).skip(skip).limit(limit)

    transactions = []
    for transaction_doc in transactions_cursor:
        transactions.append(convert_transaction_to_response(transaction_doc))

    return transactions


@router.delete("/{expense_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_user_expense(
    expense_id: str,
    current_user: dict = Depends(get_current_user)
):
    """Delete an expense and its associated transactions."""
    user_id = str(current_user["_id"])

    # Verify expense belongs to user
    expense_collection = get_collection_expense()
    if expense_collection is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database connection error"
        )

    # Check if expense exists and belongs to user
    from bson import ObjectId
    try:
        expense_query_id = ObjectId(expense_id)
    except:
        expense_query_id = expense_id

    expense = expense_collection.find_one({"_id": expense_query_id})
    if not expense:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Expense not found"
        )

    if expense["user_id"] != user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not authorized to delete this expense"
        )

    previous_spend = capture_monthly_spend(user_id, expense["created_at"])
    # Delete expense (this will also clean up transactions and user references)
    if not delete_expense(expense_id):
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to delete expense"
        )

    evaluate_budget_thresholds(user_id, expense["created_at"], previous_spend)
    receipt_id = expense.get("receipt_id")
    if receipt_id:
        database = get_db()
        if database is None:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Expense was deleted, but its receipt could not be removed"
            )
        try:
            GridFSBucket(database, bucket_name=RECEIPT_BUCKET_NAME).delete(ObjectId(receipt_id))
        except NoFile:
            pass
        except PyMongoError as error:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Expense was deleted, but its receipt could not be removed"
            ) from error

    return {"message": "Expense deleted successfully"}


@router.post("/transactions", response_model=TransactionResponse, status_code=status.HTTP_201_CREATED)
async def create_transaction(
    transaction: TransactionCreate,
    current_user: dict = Depends(get_current_user)
):
    """Create a new transaction manually."""
    user_id = str(current_user["_id"])

    # Create transaction document
    transaction_doc = {
        "user_id": user_id,
        "expense_id": transaction.expense_id,
        "category": transaction.category,
        "amount": transaction.amount,
        "description": transaction.description,
        "created_at": datetime.utcnow()
    }

    # Insert transaction into database
    if not insert_transaction(transaction_doc):
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to create transaction"
        )

    # Get the created transaction to return
    transaction_collection = get_collection_transactions()
    if transaction_collection is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database connection error"
        )

    created_transaction = transaction_collection.find_one({
        "user_id": user_id,
        "expense_id": transaction.expense_id,
        "amount": transaction.amount
    }, sort=[("created_at", -1)])

    if not created_transaction:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to retrieve created transaction"
        )

    return convert_transaction_to_response(created_transaction)


@router.get("/recurring-templates", response_model=List[RecurringTemplateResponse])
async def get_recurring_templates(current_user: dict = Depends(get_current_user)):
    database = get_db()
    if database is None:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Database connection error")
    templates = database["recurring_templates"].find(
        {"user_id": str(current_user["_id"])}
    ).sort("next_due_date", 1)
    return [convert_recurring_template_to_response(template) for template in templates]


@router.post(
    "/recurring-templates",
    response_model=RecurringTemplateResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_recurring_template(
    template: RecurringTemplateCreate,
    current_user: dict = Depends(get_current_user),
):
    database = get_db()
    if database is None:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Database connection error")
    title = template.title.strip()
    category = template.category.strip()
    description = template.description.strip()
    if not title or not category or not description:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Required fields cannot be blank")
    document = {
        "user_id": str(current_user["_id"]),
        "title": title,
        "category": category,
        "amount": template.amount,
        "description": description,
        "frequency": template.frequency,
        "start_date": template.start_date.isoformat(),
        "next_due_date": template.start_date.isoformat(),
        "anchor_day": template.start_date.day,
        "created_at": datetime.utcnow(),
    }
    result = database["recurring_templates"].insert_one(document)
    document["_id"] = result.inserted_id
    return convert_recurring_template_to_response(document)


@router.delete("/recurring-templates/{template_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_recurring_template(
    template_id: str,
    current_user: dict = Depends(get_current_user),
):
    from bson import ObjectId
    try:
        template_object_id = ObjectId(template_id)
    except Exception:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Recurring template not found")
    database = get_db()
    if database is None:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Database connection error")
    result = database["recurring_templates"].delete_one({
        "_id": template_object_id,
        "user_id": str(current_user["_id"]),
    })
    if result.deleted_count == 0:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Recurring template not found")


@router.post(
    "/recurring-templates/{template_id}/confirm",
    response_model=ExpenseResponse,
    status_code=status.HTTP_201_CREATED,
)
async def confirm_recurring_expense(
    template_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Create one due expense only after an authenticated user confirms it."""
    from bson import ObjectId
    try:
        template_object_id = ObjectId(template_id)
    except Exception:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Recurring template not found")
    database = get_db()
    if database is None:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Database connection error")
    user_id = str(current_user["_id"])
    templates = database["recurring_templates"]
    template = templates.find_one({"_id": template_object_id, "user_id": user_id})
    if template is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Recurring template not found")

    due_date = date.fromisoformat(template["next_due_date"])
    if due_date > date.today():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"This recurring expense is not due until {due_date.isoformat()}"
        )

    expense_doc = {
        "title": template["title"],
        "category": template["category"],
        "amount": template["amount"],
        "description": template["description"],
        "created_at": datetime.combine(due_date, time.min),
        "user_id": user_id,
        "recurring_template_id": str(template_object_id),
    }
    previous_spend = capture_monthly_spend(user_id, expense_doc["created_at"])
    inserted_id = insert_expense(expense_doc)
    if inserted_id is None:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to create recurring expense")
    if not insert_transaction({
        "user_id": user_id,
        "expense_id": str(inserted_id),
        "category": expense_doc["category"],
        "amount": expense_doc["amount"],
        "description": expense_doc["description"],
        "created_at": expense_doc["created_at"],
    }, update_total_spent=False):
        delete_expense(str(inserted_id))
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to create recurring expense transaction")

    next_due_date = advance_recurring_date(due_date, template["frequency"], template["anchor_day"])
    updated_template = templates.update_one(
        {"_id": template_object_id, "user_id": user_id, "next_due_date": due_date.isoformat()},
        {"$set": {"next_due_date": next_due_date.isoformat()}}
    )
    if updated_template.matched_count == 0:
        delete_expense(str(inserted_id))
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Recurring template changed; refresh and confirm again"
        )

    expense_collection = get_collection_expense()
    created_expense = expense_collection.find_one({"_id": inserted_id, "user_id": user_id}) if expense_collection else None
    if created_expense is None:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to retrieve recurring expense")
    evaluate_budget_thresholds(user_id, expense_doc["created_at"], previous_spend)
    return convert_expense_to_response(created_expense)
