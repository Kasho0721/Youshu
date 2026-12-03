"""D40-5：财税问答台账引用契约测试。"""

from __future__ import annotations

import json
from datetime import date as DateOnly
from decimal import Decimal
from types import SimpleNamespace

from sqlmodel import Session

from app import db
from app.db import engine
from app.models import LedgerEntry, Message, utcnow
from app.routers import chat as chat_router
from app.services.legal import LEGAL_VERSION

PASSWORD = "password123"


def register_user(client, username: str) -> dict[str, str]:
    response = client.post(
        "/api/auth/register",
        json={"username": username, "password": PASSWORD, "agree": True,
              "terms_version": LEGAL_VERSION},
    )
    assert response.status_code == 200, response.text
    headers = {"Authorization": f"Bearer {response.json()['access_token']}"}
    saved = client.put(
        "/api/company",
        json={"name": f"{username}有限公司", "short_name": username,
              "taxpayer_type": "small", "industry": "批发零售", "region": "广东省深圳市"},
        headers=headers,
    )
    assert saved.status_code == 200, saved.text
    return headers


def company_id(client, headers: dict[str, str]) -> int:
    return int(client.get("/api/company", headers=headers).json()["id"])


def add_entry(company: int, *, total: str = "1908.00", index: int = 0) -> int:
    now = utcnow()
    entry = LedgerEntry(
        company_id=company, direction="expense", date=DateOnly(2026, 10, 12),
        counterparty_name="张三餐饮店", counterparty_tax_id="FORBIDDEN-TAX-ID",
        item_summary="客户招待餐费", amount=Decimal(total), tax_rate=Decimal("0.06"),
        tax_amount=Decimal("108.00"), total=Decimal(total), category="业务招待费",
        invoice_number=f"FORBIDDEN-INVOICE-{index}", file_id="file-is-private" if index == 0 else None,
        note="FORBIDDEN-NOTE", created_at=now, updated_at=now,
    )
    with Session(engine) as session:
        session.add(entry)
        session.commit()
        session.refresh(entry)
        return int(entry.id)


def parse_sse(text: str) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    for block in text.split("\n\n"):
        if not block.strip():
            continue
        lines = dict(line.split(": ", 1) for line in block.splitlines())
        events.append((lines["event"], json.loads(lines["data"])))
    return events


def _data_route() -> SimpleNamespace:
    return SimpleNamespace(doc_ids=[], method="mock", needs_data=True)


# 固定查询期间，避免默认「本季度」随运行日期变化导致夹具账目（2026-10-12）查不到
_TOOL_ARGS = {"start": "2026-10-01", "end": "2026-10-31", "limit": 20}


def setup_data_chat(monkeypatch, answer: str, tool_arguments: str | None = None) -> None:
    arguments = tool_arguments if tool_arguments is not None else json.dumps(_TOOL_ARGS)
    async def fake_route(question, previous_question):
        return _data_route()

    monkeypatch.setattr(chat_router.router_service, "route", fake_route)
    monkeypatch.setattr(chat_router.chat_context, "load_data_summary", lambda *args: None)
    calls = {"count": 0}

    async def fake_stream_with_tools(messages, tools, **kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            yield ("tool_calls", [{"id": "call_ledger", "name": "query_ledger", "arguments": arguments}])
        else:
            yield ("text", answer)

    async def fake_chat_json(messages, **kwargs):
        return {"items": []}

    monkeypatch.setattr(chat_router.llm, "stream_with_tools", fake_stream_with_tools)
    monkeypatch.setattr(chat_router.llm, "chat_json", fake_chat_json)


def test_refs_are_validated_isolated_cleaned_and_returned_in_history(client, monkeypatch):
    owner_headers = register_user(client, "data_refs_owner")
    other_headers = register_user(client, "data_refs_other")
    owner_id = company_id(client, owner_headers)
    other_id = company_id(client, other_headers)
    valid_id = add_entry(owner_id)
    other_entry_id = add_entry(other_id, total="777.00")
    answer = (f"这笔支出是 1,908.00 元 [L{valid_id}]，另有 [L999999] "
              f"和 [L{other_entry_id}]。")
    setup_data_chat(monkeypatch, answer)

    response = client.post("/api/chat/stream", json={"message": "查这笔招待费"}, headers=owner_headers)
    events = parse_sse(response.text)
    assert [name for name, _ in events] == ["meta", "delta", "data_refs", "done", "suggestions"]
    ref_event = next(payload for name, payload in events if name == "data_refs")
    assert [item["ref"] for item in ref_event["items"]] == [f"L{valid_id}"]
    item = ref_event["items"][0]
    assert item == {"ref": f"L{valid_id}", "date": "2026-10-12", "direction": "expense",
                    "counterparty": "张三餐饮店", "summary": "客户招待餐费",
                    "category": "业务招待费", "total": 1908.0, "has_attachment": True}
    assert not {"counterparty_tax_id", "invoice_number", "note", "file_id"} & item.keys()

    conversation_id = events[0][1]["conversation_id"]
    history = client.get(f"/api/chat/conversations/{conversation_id}/messages", headers=owner_headers).json()
    assistant = history[-1]
    assert assistant["data_refs"] == [item]
    assert assistant["content"] == f"这笔支出是 1,908.00 元 [L{valid_id}]，另有 和。"
    assert f"L{other_entry_id}" not in assistant["content"]
    assert "L999999" not in assistant["content"]
    assert "FORBIDDEN" not in response.text


def test_no_data_refs_event_when_no_valid_marker_is_cited(client, monkeypatch):
    headers = register_user(client, "data_refs_none")
    add_entry(company_id(client, headers))
    setup_data_chat(monkeypatch, "没有找到对应账目 [L999999]。")

    response = client.post("/api/chat/stream", json={"message": "查一下"}, headers=headers)
    events = parse_sse(response.text)
    assert [name for name, _ in events] == ["meta", "delta", "done", "suggestions"]
    conversation_id = events[0][1]["conversation_id"]
    history = client.get(f"/api/chat/conversations/{conversation_id}/messages", headers=headers).json()
    assert history[-1]["data_refs"] == []
    assert history[-1]["content"] == "没有找到对应账目。"


def test_data_refs_are_capped_at_ten(client, monkeypatch):
    headers = register_user(client, "data_refs_cap")
    owner_id = company_id(client, headers)
    ids = [add_entry(owner_id, total=str(100 + index), index=index) for index in range(11)]
    answer = " ".join(f"[L{entry_id}]" for entry_id in ids)
    setup_data_chat(monkeypatch, answer, tool_arguments=json.dumps(_TOOL_ARGS))

    response = client.post("/api/chat/stream", json={"message": "列出招待费"}, headers=headers)
    events = parse_sse(response.text)
    ref_event = next(payload for name, payload in events if name == "data_refs")
    assert [item["ref"] for item in ref_event["items"]] == [f"L{entry_id}" for entry_id in ids[:10]]
    assert len(ref_event["items"]) == 10


def test_old_message_schema_gets_data_refs_column(monkeypatch, tmp_path):
    target_engine = db.create_db_engine(f"sqlite:///{(tmp_path / 'old-message.db').as_posix()}")
    with target_engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE message (id INTEGER PRIMARY KEY, conversation_id INTEGER NOT NULL, "
            "role VARCHAR(16) NOT NULL, content TEXT, citations TEXT, basis VARCHAR(16) NOT NULL, "
            "created_at DATETIME NOT NULL)"
        )
        connection.exec_driver_sql(
            "INSERT INTO message (id, conversation_id, role, content, citations, basis, created_at) "
            "VALUES (1, 1, 'user', '旧消息', '[]', 'policy', '2026-01-01 00:00:00')"
        )
    monkeypatch.setattr(db, "engine", target_engine)
    db.init_db()
    db.init_db()
    with target_engine.connect() as connection:
        columns = {row[1] for row in connection.exec_driver_sql("PRAGMA table_info(message)").all()}
    assert "data_refs" in columns
    with Session(target_engine) as session:
        message = session.get(Message, 1)
        assert message is not None
        assert message.data_refs == "[]"
