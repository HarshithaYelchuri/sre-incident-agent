from agent.conversation_store import ConversationStore


def test_conversation_store_refreshes_expiration_and_returns_copies(monkeypatch):
    now = [10.0]
    monkeypatch.setattr("agent.conversation_store.time.monotonic", lambda: now[0])
    store = ConversationStore(ttl_seconds=5)
    original = [{"role": "user", "content": "hello"}]
    store.set("session-1", original)

    now[0] = 14.0
    loaded = store.get("session-1")
    loaded[0]["content"] = "changed"
    assert store.get("session-1") == original

    now[0] = 19.0
    assert store.get("session-1") is None


def test_conversation_store_evicts_the_least_recently_used_entry():
    store = ConversationStore(max_conversations=2)
    store.set("first", [])
    store.set("second", [])
    assert store.get("first") == []
    store.set("third", [])

    assert store.get("first") == []
    assert store.get("second") is None
