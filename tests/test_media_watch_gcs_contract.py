import json
import pytest
from google.api_core.exceptions import NotFound, PreconditionFailed
from apps.media_watch.artifacts import GCSArtifactStore

class FakeBlob:
    def __init__(self, state):
        self.state = state
        self.generation = None
    def reload(self):
        if self.state["data"] is None:
            raise NotFound("missing")
        self.generation = self.state["generation"]
    def download_as_bytes(self, if_generation_match=None):
        if self.state["data"] is None:
            raise NotFound("missing")
        if if_generation_match is not None and if_generation_match != self.state["generation"]:
            raise PreconditionFailed("changed")
        return self.state["data"]
    def upload_from_string(self, data, *, content_type, if_generation_match):
        current = self.state["generation"] if self.state["data"] is not None else 0
        if current != if_generation_match:
            raise PreconditionFailed("changed")
        self.state["generation"] += 1
        self.state["data"] = data

def adapter(monkeypatch):
    state = {"data": None, "generation": 0}
    store = GCSArtifactStore.__new__(GCSArtifactStore)
    monkeypatch.setattr(store, "_blob", lambda key: FakeBlob(state))
    return store, state

def test_gcs_create_only_cas_token_and_conflict(monkeypatch):
    store, state = adapter(monkeypatch)
    empty, generation = store.read_json_with_generation("items/demo.json")
    assert empty is None and generation == 0
    first = store.replace_atomic("items/demo.json", b'{"a":1}', expected_generation=generation)
    with pytest.raises(PreconditionFailed):
        store.replace_atomic("items/demo.json", b'{"a":2}', expected_generation=generation)
    assert json.loads(state["data"]) == {"a":1}
    assert store.read_json_with_generation("items/demo.json") == ({"a":1}, first)
    store.replace_atomic("items/demo.json", b'{"a":3}', expected_generation=first)
    assert json.loads(state["data"]) == {"a":3}

def test_gcs_content_read_uses_observed_generation(monkeypatch):
    store, state = adapter(monkeypatch)
    state.update(data=b'{"a":1}', generation=3)
    class RacingBlob(FakeBlob):
        def reload(self):
            super().reload()
            self.state.update(data=b'{"a":2}',generation=4)
    monkeypatch.setattr(store, "_blob", lambda key: RacingBlob(state))
    with pytest.raises(PreconditionFailed):
        store.read_json_with_generation("items/demo.json")
