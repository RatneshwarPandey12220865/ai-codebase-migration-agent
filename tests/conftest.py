import shutil
from pathlib import Path

import pytest

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"


@pytest.fixture
def py2_repo(tmp_path) -> Path:
    dest = tmp_path / "legacy_py2_app"
    shutil.copytree(EXAMPLES / "legacy_py2_app", dest)
    return dest


@pytest.fixture
def cjs_repo(tmp_path) -> Path:
    dest = tmp_path / "legacy_cjs_app"
    shutil.copytree(EXAMPLES / "legacy_cjs_app", dest)
    return dest


class FakeMessage:
    def __init__(self, content):
        self.content = content


class FakeLLM:
    """Scripted chat model: routes on a substring of the system prompt."""

    def __init__(self, routes: dict[str, str | list[str]]):
        self.routes = routes
        self.calls: list[tuple[str, str]] = []

    def invoke(self, messages):
        system, user = messages[0].content, messages[-1].content
        self.calls.append((system, user))
        for key, reply in self.routes.items():
            if key in system:
                if isinstance(reply, list):
                    return FakeMessage(reply.pop(0) if len(reply) > 1 else reply[0])
                return FakeMessage(reply)
        return FakeMessage("NO_CHANGES")
