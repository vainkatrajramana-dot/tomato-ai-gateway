from __future__ import annotations

import asyncio
from typing import Any, Dict


ORDERS: Dict[str, Dict[str, Any]] = {
    "TMT-1001": {
        "order_id": "TMT-1001",
        "status": "delivered",
        "items": ["Tomato rice", "Lemonade"],
        "total_inr": 325.0,
        "refunded": False,
    },
    "TMT-1002": {
        "order_id": "TMT-1002",
        "status": "preparing",
        "items": ["Paneer wrap"],
        "total_inr": 180.0,
        "refunded": False,
    },
    "TMT-1003": {
        "order_id": "TMT-1003",
        "status": "delivered",
        "items": ["Masala dosa"],
        "total_inr": 210.0,
        "refunded": True,
    },
}

_ORDER_LOCKS: Dict[str, asyncio.Lock] = {
    order_id: asyncio.Lock() for order_id in ORDERS
}

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "lookup_order",
            "description": "Look up a Tomato order by its ID.",
            "parameters": {
                "type": "object",
                "properties": {"order_id": {"type": "string"}},
                "required": ["order_id"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "issue_refund",
            "description": "Refund an eligible delivered order. Only delivered, not-yet-refunded orders qualify.",
            "parameters": {
                "type": "object",
                "properties": {
                    "order_id": {"type": "string"},
                    "reason": {"type": "string"},
                },
                "required": ["order_id", "reason"],
                "additionalProperties": False,
            },
        },
    },
]


async def execute_tool(name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
    order_id = str(arguments.get("order_id", "")).strip().upper()
    lock = _ORDER_LOCKS.setdefault(order_id, asyncio.Lock())
    if name == "lookup_order":
        async with lock:
            order = ORDERS.get(order_id)
            return {"order": dict(order)} if order else {"error": "Order not found."}
    if name == "issue_refund":
        async with lock:
            order = ORDERS.get(order_id)
            if not order:
                return {"error": "Order not found; no refund was issued."}
            if order["status"] != "delivered":
                return {"error": "Only delivered orders are eligible; no refund was issued."}
            if order["refunded"]:
                return {"error": "This order has already been refunded."}
            order["refunded"] = True
            order["refund_reason"] = str(arguments.get("reason", ""))[:240]
            return {
                "refunded": True,
                "order_id": order_id,
                "amount_inr": order["total_inr"],
            }
    return {"error": "Unknown tool."}


def reset_orders() -> None:
    ORDERS["TMT-1001"]["refunded"] = False
    ORDERS["TMT-1001"].pop("refund_reason", None)
    ORDERS["TMT-1002"]["refunded"] = False
    ORDERS["TMT-1002"].pop("refund_reason", None)
    ORDERS["TMT-1003"]["refunded"] = True
