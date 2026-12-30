"""
Conversation context manager.

Keeps each session's message history and memory. What is worth remembering from a conversation depends on
its domain, so plug-ins keep their own per-session state (for Cardano: addresses, hashes, pool IDs) and
read every message; this module only stores it. Knowledge base references are kept here for any API whose
results carry knowledge entries (the built-in "evidence" transform).
"""
import time
from typing import Any
from dataclasses import dataclass, field


@dataclass
class SessionMemory:
    """What a session remembers besides its messages."""
    # Knowledge references (from APIs with the "evidence" transform)
    kb_entry_ids: list[str] = field(default_factory=list)      # e.g. "e_01HQRST"
    kb_chunk_ids: list[str] = field(default_factory=list)       # e.g. "c_01HQRST_01"
    kb_source_urls: list[str] = field(default_factory=list)     # source/provenance URLs
    kb_concepts: list[str] = field(default_factory=list)        # document titles, categories, technical terms

    # The APIs the last answer used (a companion counts as the API it came with): follow-ups reuse them
    last_apis: list = field(default_factory=list)

    # Each plug-in's per-session state, by plug-in name
    plugins: dict = field(default_factory=dict)

    def __getattr__(self, name: str):
        # A plug-in's remembered values read as attributes of the memory (memory.payment_addresses).
        for state in self.__dict__.get("plugins", {}).values():
            if hasattr(state, name):
                return getattr(state, name)
        raise AttributeError(name)

    # KB-specific helpers — bounded, most recent first, deduped
    def add_kb_entry_id(self, entry_id: str):
        if entry_id in self.kb_entry_ids:
            self.kb_entry_ids.remove(entry_id)
        self.kb_entry_ids.insert(0, entry_id)
        del self.kb_entry_ids[20:]

    def add_kb_chunk_id(self, chunk_id: str):
        if chunk_id in self.kb_chunk_ids:
            self.kb_chunk_ids.remove(chunk_id)
        self.kb_chunk_ids.insert(0, chunk_id)
        del self.kb_chunk_ids[30:]

    def add_kb_source_url(self, url: str):
        if url in self.kb_source_urls:
            self.kb_source_urls.remove(url)
        self.kb_source_urls.insert(0, url)
        del self.kb_source_urls[10:]

    def add_kb_concept(self, concept: str):
        if concept in self.kb_concepts:
            self.kb_concepts.remove(concept)
        self.kb_concepts.insert(0, concept)
        del self.kb_concepts[20:]

    @property
    def last_api_consulted(self) -> str:
        """last_apis as text: one id, or several joined with ", " (empty before any call)."""
        return ", ".join(self.last_apis)

    @last_api_consulted.setter
    def last_api_consulted(self, value: str) -> None:
        self.last_apis = [a.strip() for a in value.split(",") if a.strip()]

    def get_context_summary(self) -> str:
        """A text summary of what the session remembers, for the system prompt. Plug-in state with a
        summary() method contributes its own lines."""
        parts = []
        for state in self.plugins.values():
            text = state.summary() if hasattr(state, "summary") else ""
            if text:
                parts.append(text)
        if self.kb_entry_ids:
            parts.append(f"Remembered KB entry IDs: {', '.join(self.kb_entry_ids[:10])}")
        if self.kb_chunk_ids:
            parts.append(f"Remembered KB chunk IDs: {', '.join(self.kb_chunk_ids[:10])}")
        if self.kb_source_urls:
            parts.append(f"Remembered KB source URLs: {', '.join(self.kb_source_urls[:5])}")
        if self.kb_concepts:
            parts.append(f"Remembered KB concepts/topics: {', '.join(self.kb_concepts[:10])}")
        if self.last_api_consulted:
            parts.append(f"Last API consulted: {self.last_api_consulted}")
        return "\n".join(parts) if parts else "No identifiers remembered yet."


class ConversationContext:
    """
    Manages conversation history and entity memory across sessions.

    Usage:
        ctx = ConversationContext(max_messages=20)
        ctx.add_user_message("session-1", "Show me stake1abc...")
        ctx.add_assistant_message("session-1", "Here's the account...")
        messages = ctx.get_messages("session-1")
        memory = ctx.get_memory("session-1")
    """

    def __init__(self, max_messages: int = 20, session_ttl_seconds: int = 3600, max_sessions: int = 1000,
                 plugins: list | None = None):
        """``session_ttl_seconds``: forget a session idle this long (0 = never).
        ``max_sessions``: most sessions kept; at the limit the least recently active is dropped
        to make room for a new one (0 = no limit)."""
        self.max_messages = max_messages
        self.session_ttl_seconds = session_ttl_seconds
        self.max_sessions = max_sessions
        self._sessions: dict[str, dict[str, Any]] = {}
        self.plugins = list(plugins or [])   # plug-ins with per-session state (mars.plugins.Plugin)

    def _expired(self, session: dict, now: float) -> bool:
        return self.session_ttl_seconds > 0 and now - session["last_active"] > self.session_ttl_seconds

    def _ensure_session(self, session_id: str):
        now = time.time()
        existing = self._sessions.get(session_id)
        if existing is not None and not self._expired(existing, now):
            return
        # Only a new session adds memory, so this is where old ones are let go.
        if self.session_ttl_seconds > 0:
            self.cleanup_stale(self.session_ttl_seconds)
        if self.max_sessions > 0:
            while len(self._sessions) >= self.max_sessions:
                oldest = min(self._sessions, key=lambda sid: self._sessions[sid]["last_active"])
                del self._sessions[oldest]
        self._sessions[session_id] = {
            "messages": [],
            "memory": self._new_memory(),
            "created_at": now,
            "last_active": now,
        }

    def _new_memory(self) -> "SessionMemory":
        memory = SessionMemory()
        for p in self.plugins:
            state = p.new_state()
            if state is not None:
                memory.plugins[p.name] = state
        return memory

    def _observe(self, session_id: str, text: str, role: str, **kw):
        memory = self._sessions[session_id]["memory"]
        for p in self.plugins:
            p.observe(memory.plugins.get(p.name), text, role, **kw)

    def remember_api_result(self, session_id: str, tool_name: str, arguments: dict, payload: Any, api_id: str = ""):
        """A tool call succeeded: each plug-in stores what it needs from it."""
        self._ensure_session(session_id)
        memory = self._sessions[session_id]["memory"]
        for p in self.plugins:
            p.remember(memory.plugins.get(p.name), api_id, tool_name, arguments or {}, payload)

    def expand_references(self, session_id: str, text: str) -> str:
        """The reply with shortened values written in full, by each plug-in."""
        memory = self.get_memory(session_id)
        for p in self.plugins:
            text = p.expand_references(memory.plugins.get(p.name), text)
        return text

    def has_session(self, session_id: str) -> bool:
        """Whether the session exists and hasn't expired. Unlike get_memory(), never creates one."""
        session = self._sessions.get(session_id)
        return session is not None and not self._expired(session, time.time())

    def add_user_message(self, session_id: str, content: str):
        """Add a user message (plug-ins read it, e.g. to remember identifiers)."""
        self._ensure_session(session_id)
        self._observe(session_id, content, "user")
        self._sessions[session_id]["messages"].append({
            "role": "user",
            "content": content,
        })
        self._trim(session_id)
        self._sessions[session_id]["last_active"] = time.time()

    def add_assistant_message(self, session_id: str, content: str | list):
        """Add an assistant message (text or tool_use blocks)."""
        self._ensure_session(session_id)
        if isinstance(content, str):
            self._observe(session_id, content, "assistant")
        self._sessions[session_id]["messages"].append({
            "role": "assistant",
            "content": content,
        })
        self._trim(session_id)
        self._sessions[session_id]["last_active"] = time.time()

    def add_tool_result(self, session_id: str, tool_use_id: str, result: str):
        """Add a tool result message."""
        self._ensure_session(session_id)
        self._observe(session_id, result, "tool")
        self._sessions[session_id]["messages"].append({
            "role": "user",
            "content": [{
                "type": "tool_result",
                "tool_use_id": tool_use_id,
                "content": result,
            }],
        })
        self._sessions[session_id]["last_active"] = time.time()

    def add_tool_result_batch(self, session_id: str, results: list[dict]):
        """Add multiple tool results as a single user message (Anthropic format)."""
        self._ensure_session(session_id)
        for r in results:
            if isinstance(r.get("content"), str):
                self._observe(session_id, r["content"], "tool")
        self._sessions[session_id]["messages"].append({
            "role": "user",
            "content": results,
        })
        self._sessions[session_id]["last_active"] = time.time()

    def get_messages(self, session_id: str) -> list[dict]:
        """Get the message history for a session."""
        self._ensure_session(session_id)
        return self._sessions[session_id]["messages"].copy()

    def get_memory(self, session_id: str) -> "SessionMemory":
        """Get the memory for a session."""
        self._ensure_session(session_id)
        return self._sessions[session_id]["memory"]

    def clear_session(self, session_id: str):
        """Clear a session's history and memory."""
        if session_id in self._sessions:
            del self._sessions[session_id]

    def list_sessions(self) -> list[str]:
        """Return all active (unexpired) session IDs."""
        now = time.time()
        return [sid for sid, s in self._sessions.items() if not self._expired(s, now)]

    def _trim(self, session_id: str):
        """Keep only the last max_messages messages."""
        msgs = self._sessions[session_id]["messages"]
        if len(msgs) > self.max_messages:
            self._sessions[session_id]["messages"] = msgs[-self.max_messages:]

    def cleanup_stale(self, max_age_seconds: int = 3600):
        """Remove sessions older than max_age_seconds."""
        now = time.time()
        stale = [sid for sid, s in self._sessions.items()
                 if now - s["last_active"] > max_age_seconds]
        for sid in stale:
            del self._sessions[sid]
