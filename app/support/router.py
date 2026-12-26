import logging
import re

from fastapi import APIRouter
from pydantic import AliasChoices, BaseModel, Field

from app.config import get_settings
from app.orders.access import not_found
from app.ratelimit import per_user
from app.security import CurrentUser
from app.support import assistant, grounding
from app.support.facts import Facts, NoAccess

log = logging.getLogger("tomato.support")
router = APIRouter(prefix="/api/support", tags=["support"])
_ORDER_ID = re.compile(r"\bord_[0-9a-f]{32}\b")


class AskBody(BaseModel):
    question: str = Field(
        min_length=1,
        max_length=1000,
        examples=["Where is my order?"],
        validation_alias=AliasChoices("question", "message", "query", "text"),
    )
    order_id: str | None = Field(
        None,
        max_length=80,
        description="Defaults to your latest active order",
        validation_alias=AliasChoices("order_id", "orderId"),
    )


class Answer(BaseModel):
    answer: str
    order_id: str | None
    status: str | None = Field(description="Read from the database, not from the model")
    eta_seconds: int | None
    delay_reason: str | None
    is_late: bool | None
    sources: list[dict] = Field(description="Tool calls the answer is based on")
    answered_by: str = Field(description="claude, or rules when the model was unavailable or could not be verified")


@router.post("/ask", dependencies=[per_user("support", 20, 30)])
async def ask(body: AskBody, user: CurrentUser) -> Answer:
    """Answers "where is my order?" and "why is it late?" from live order data."""
    facts = Facts(user)
    mentioned = _ORDER_ID.search(body.question)
    order_id = body.order_id or (mentioned.group() if mentioned else None) or await facts.latest_order_id()
    if order_id is None:
        return Answer(
            answer="I can't find any orders on your account.",
            order_id=None,
            status=None,
            eta_seconds=None,
            delay_reason=None,
            is_late=None,
            sources=[{"tool": "list_my_orders", "arguments": {}}],
            answered_by="rules",
        )
    try:
        await facts.view(order_id)
    except NoAccess:
        raise not_found(order_id) from None

    text, answered_by = None, "rules"
    if get_settings().anthropic_api_key:
        try:
            reply, seen = await assistant.ask(facts, body.question, order_id)
            about = reply["order_id"] or order_id
            # Compare with a fresh read: the order may have moved while the model was writing.
            why = grounding.problem(
                reply["answer"], reply["status"], reply["eta_minutes"], await Facts(user).get_order_status(about), seen
            )
            if why:
                raise assistant.Unusable(f"not grounded: {why}")
            text, order_id, answered_by = reply["answer"], about, "claude"
        except (assistant.Unusable, NoAccess) as exc:
            log.warning("support fell back to rules: %s", exc)

    if text is None:
        facts = Facts(user)
        status = await facts.call("get_order_status", {"order_id": order_id})
        delay = await facts.call("get_delay_analysis", {"order_id": order_id})
        text = grounding.template(status, delay)
    final = await Facts(user).view(order_id)
    delay = await Facts(user).get_delay_analysis(order_id)
    return Answer(
        answer=text,
        order_id=order_id,
        status=final.status,
        eta_seconds=final.eta_seconds(),
        delay_reason=delay["reason"],
        is_late=delay["is_late"],
        sources=facts.used,
        answered_by=answered_by,
    )
