from harness import events as ev


PRUNABLE = (ev.ASSISTANT_MESSAGE, ev.TOOL_RESULT, ev.LLM_USAGE, ev.STEP_END)


class EventView:
    """Single-session execution history. Replay always uses the original store."""

    def __init__(self, store, session_id):
        self.store = store
        self.session_id = session_id
        self.last_seq = -1
        self.events = []

    def sync(self):
        high, incoming = self.store.read_delta(self.session_id, self.last_seq)
        self.events.extend(incoming)
        if any(event.type in (ev.COMPACTION_SUMMARY, ev.TURN_END) for event in incoming):
            checkpoint = next((event for event in reversed(self.events) if event.type == ev.COMPACTION_SUMMARY), None)
            if checkpoint:
                closed = next((event.seq for event in reversed(self.events) if event.type == ev.TURN_END), -1)
                cut = min(closed, checkpoint.data.get("covers_to_seq", -1))
                self.events = [event for event in self.events if event.seq > cut or event.type not in PRUNABLE]
        self.last_seq = high
        return self.events
