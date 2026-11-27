#!/usr/bin/env python3
"""Load Claude Duet messages into knowledge-search.

Claude Duet (the Claude app's chat with channels and threads) keeps its
conversation on Anthropic's servers. The Claude session in Duet reads it with
its own tools and pipes it here as JSON Lines, one message per line:

  {"id": "cmsg_...", "thread_id": "cmsg_...", "channel": "Claude",
   "author": "user" | "agent", "author_name": "まに", "text": "...",
   "sent_at": "2026-11-27T01:53:05Z", "thread_title": "..."}

source_id is duet:<message id>, so sending the same message again overwrites it.
Usage on the server:  ssh <server> 'python3 ~/dev/knowledge-search/scripts/ingest_duet.py' < messages.jsonl
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ingest_hermes_sessions import _load_env, _post  # noqa: E402  same bulk API client

JST = timezone(timedelta(hours=9))


def _iso(ts: str | None) -> str | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(JST).isoformat()
    except ValueError:
        return None


def document(m: dict) -> dict | None:
    text = (m.get("text") or "").strip()
    mid = m.get("id")
    if not text or not mid:
        return None
    role = "user" if m.get("author") == "user" else "assistant"
    channel = m.get("channel") or "duet"
    thread = m.get("thread_id") or mid
    name = m.get("author_name") or ("まに" if role == "user" else "Claude")
    title = m.get("thread_title") or f"Claude Duet / {channel}"
    return {
        "kind": "chat",
        "title": title,
        "body": f"[{name}] {role}: {text}",
        "tags": ["claude", "duet", channel],
        "agent": "claude-duet",
        "session_id": f"duet:{thread}",
        "role": role,
        "source_id": f"duet:{mid}",
        "created_at": _iso(m.get("sent_at")),
        "metadata": {"source": "duet", "channel": channel, "thread_id": thread, "message_id": mid},
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Ingest Claude Duet messages (JSON Lines on stdin)")
    parser.add_argument("--batch", type=int, default=40)
    args = parser.parse_args()
    _load_env()
    docs = []
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            doc = document(json.loads(line))
        except json.JSONDecodeError:
            continue
        if doc:
            docs.append(doc)
    ingested = chunks = 0
    for i in range(0, len(docs), args.batch):
        result = _post(docs[i : i + args.batch])
        ingested += int(result.get("ingested", 0))
        chunks += int(result.get("chunks", 0))
    print(json.dumps({"messages": len(docs), "ingested": ingested, "chunks": chunks}))


if __name__ == "__main__":
    main()
