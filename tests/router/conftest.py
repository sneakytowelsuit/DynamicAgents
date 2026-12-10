from types import SimpleNamespace

import pytest

from hollow.core.types import Principal, RequestContext, SkillManifest


def skill(name, desc="does a thing", triggers=None):
    return SkillManifest(name=name, description=desc, source="t", triggers=triggers)


@pytest.fixture
def ctx():
    return RequestContext("s", "r", Principal("u"), "prompt")


@pytest.fixture
def skills():
    return [
        skill("deploy", "Deploy the service", r"\b(deploy|ship)\b"),
        skill("review", "Review code"),
        skill("sql", "Run SQL queries", r"select\s+\*"),
    ]


class FakeTypeSafe:
    """Fake AsyncTypeSafeClient: p_load maps question id -> P(load)."""

    def __init__(self, p_load=None, fail=None, delay=0.0):
        self.p_load = p_load or {}
        self.fail = fail
        self.delay = delay
        self.calls = []

    async def system_one(self, state, questions, *, model=None):
        import asyncio

        self.calls.append((state, questions, model))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            raise self.fail
        answers = {}
        for qid, q in questions.items():
            labels = list(q.criteria)
            if "load" in labels:
                p = self.p_load.get(qid, 0.0)
                probs = {"load": p, "skip": 1 - p}
            else:
                probs = {lab: self.p_load.get(lab, 0.0) for lab in labels}
                probs.setdefault("none", 0.0)
            answers[qid] = SimpleNamespace(probabilities=probs)
        return SimpleNamespace(
            answers=answers, usage=SimpleNamespace(input_tokens=10, output_tokens=2)
        )
