"""Request interpretation using LLM to extract booking/client/site."""
import json
from dataclasses import dataclass
from typing import Optional


PROMPT = """
User request:
{query}

Return JSON like:
{{
  "booking_id": "...",
  "client": "hmm" | null,
  "site": "seacargotracking" | null
}}
If booking_id is missing, set it to null. The response must always be just the json without enclosing quotes and literal 'json' text.
"""

DEFAULT_CLIENT = "hmm"
DEFAULT_SITE = "seacargotracking.net"


@dataclass
class TrackingIntent:
    booking_id: str
    client: str = DEFAULT_CLIENT
    site: str = DEFAULT_SITE
    raw_query: Optional[str] = None


@dataclass
class ValidationError:
    message: str
    reason: str


def interpret_query(query: str, client, model: str) -> dict:
    prompt = PROMPT.format(query=query)
    response = client.chat.completions.create(
        model=model,
        messages=[{"role": "user", "content": prompt}],
    )
    response_text = response.choices[0].message.content or ""
    try:
        data = json.loads(response_text)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Interpreter returned invalid JSON: {response_text}") from exc
    return data


def interpret(payload: dict, client, model: str) -> tuple[Optional[TrackingIntent], Optional[ValidationError]]:
    raw_query = payload.get("query") or payload.get("message")
    booking_id = (payload.get("booking_id") or "").strip()
    client_hint = payload.get("client") or payload.get("carrier")

    if raw_query and not booking_id:
        parsed = interpret_query(raw_query, client, model)
        booking_id = parsed.get("booking_id") or ""
        client_hint = parsed.get("client") or ""

    if not booking_id:
        return None, ValidationError(
            message="Booking ID required",
            reason="missing_booking_id",
        )

    client = (client_hint or DEFAULT_CLIENT).lower()

    return TrackingIntent(
        booking_id=booking_id,
        client=client,
        site=DEFAULT_SITE,
        raw_query=raw_query,
    ), None
