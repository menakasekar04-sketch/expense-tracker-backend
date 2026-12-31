from services.ai_provider import stream_text
from utils.db import get_all_transactions, get_spending_summary, get_categories


def get_user_financial_data(user_id: str = None):
    """Fetch a user's transactions and category data for financial assistance."""
    transactions = get_all_transactions(user_id)
    spending_summary = get_spending_summary(user_id)
    categories = get_categories(user_id)
    return {
        "transactions": transactions,
        "spending_summary": spending_summary,
        "categories": categories,
        "total_transactions": len(transactions) if transactions else 0,
    }


def _format_inr(value: object) -> str:
    try:
        return f"INR {float(value):,.2f}"
    except (TypeError, ValueError):
        return "INR amount unavailable"


def _format_percent(value: object) -> str:
    try:
        return f"{float(value):.1f}%"
    except (TypeError, ValueError):
        return "percentage unavailable"


def support_agent(user_message: str, user_context: dict = None):
    """Yield a stateless OpenAI chat response grounded in the supplied finances."""
    if isinstance(user_context, str):
        financial_data = get_user_financial_data(user_context)
        user_context = {
            "transactions": financial_data["transactions"],
            "spending_summary": financial_data["spending_summary"],
            "categories": financial_data["categories"],
            "total_transactions": financial_data["total_transactions"],
        }
    elif user_context is None:
        user_context = {
            "transactions": [],
            "spending_summary": {},
            "categories": [],
            "total_transactions": 0,
        }

    context_lines = ["Financial context (all amounts are INR):"]
    if user_context.get("budget") is not None:
        context_lines.extend([
            f"- Budget: {_format_inr(user_context.get('budget'))}",
            f"- Total spent: {_format_inr(user_context.get('total_spent', 0))}",
            f"- Remaining budget: {_format_inr(user_context.get('remaining_budget', 0))}",
            f"- Budget utilization: {_format_percent(user_context.get('budget_utilization', 0))}",
        ])

    context_lines.append(
        f"- Total transactions: {user_context.get('total_transactions', len(user_context.get('transactions', [])))}"
    )
    categories = user_context.get("categories", [])
    category_names = [
        category.get("name", "") for category in categories if isinstance(category, dict)
    ]
    if category_names:
        context_lines.append(f"- Available categories: {', '.join(category_names)}")

    recent_transactions = user_context.get("recent_transactions", [])
    if recent_transactions:
        context_lines.append("- Recent transactions:")
        for transaction in recent_transactions[:5]:
            context_lines.append(
                f"  - {transaction.category}: {_format_inr(transaction.amount)} "
                f"({transaction.description})"
            )

    top_categories = user_context.get("top_categories", [])
    if top_categories:
        context_lines.append("- Top spending categories:")
        for category in top_categories[:3]:
            context_lines.append(
                f"  - {category.category}: {_format_inr(category.total_amount)} "
                f"({category.percentage_of_total:.1f}%)"
            )

    monthly_trends = user_context.get("monthly_trends", [])
    if monthly_trends:
        context_lines.append("- Recent monthly spending:")
        for trend in monthly_trends[-3:]:
            context_lines.append(
                f"  - {trend.month} {trend.year}: {_format_inr(trend.total_amount)} "
                f"({trend.transaction_count} transactions)"
            )

    system_prompt = (
        "You are a helpful financial assistant for an expense management application. "
        "Answer using only the user's supplied financial context; do not invent transactions "
        "or figures. All amounts are INR. Give concise, practical expense-management guidance "
        "and clarify when the context does not contain enough information. Do not provide "
        "investment, tax, or other professional financial advice."
    )
    user_prompt = "\n".join(context_lines) + f"\n\nUser question:\n{user_message}"

    for chunk in stream_text(
        system_prompt,
        user_prompt,
        timeout_seconds=25,
        max_completion_tokens=800,
    ):
        yield chunk.replace("*", "")
