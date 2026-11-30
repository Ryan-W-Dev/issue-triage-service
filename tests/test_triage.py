import pytest
from triage_agent import TriageResult

from triage_service.config import Settings
from triage_service.models import Job
from triage_service.triage import TriageFailed, apply_actions, make_agent_runner, stub_runner


def job(title="", body=""):
    return Job(repo="acme/widgets", issue_number=5, issue_title=title, issue_body=body)


@pytest.mark.parametrize(
    ("title", "body", "category", "priority"),
    [
        ("App crashes on save", "", "bug", "high"),
        ("Export fails", "I get an error", "bug", "medium"),
        ("Typo in the README", "", "docs", "low"),
        ("How do I change the port", "", "question", "low"),
        ("Add support for dark mode", "", "feature", "low"),
        ("Hello", "Nothing specific", "question", "low"),
        ("", "", "invalid", "low"),
    ],
)
def test_stub_rules(title, body, category, priority):
    outcome = stub_runner(job(title, body))

    assert (outcome.category, outcome.priority, outcome.source) == (category, priority, "stub")


def agent_settings(**overrides):
    values = {"triage_mode": "agent", "anthropic_api_key": "k", "github_token": "t"}
    values.update(overrides)
    return Settings(_env_file=None, **values)


def test_agent_mode_refuses_to_start_without_keys():
    with pytest.raises(RuntimeError, match="ANTHROPIC_API_KEY"):
        make_agent_runner(agent_settings(anthropic_api_key=""))


def test_agent_runner_always_does_a_dry_run_and_maps_the_result(monkeypatch):
    calls = []

    def fake_triage_issue(client, github, issue_number, settings, dry_run):
        calls.append((github.repo, issue_number, dry_run))
        return TriageResult(
            issue_number,
            {"category": "bug", "priority": "high", "duplicate_of": 7, "summary": "Same as #7."},
            [{"type": "labels", "labels": ["bug", "duplicate"]}],
            steps=4,
            stopped="end_turn",
            input_tokens=9000,
            output_tokens=400,
            cost_usd=0.044,
        )

    # The real agent function would call the model. Replace it, so this test checks
    # only the wiring between the two projects.
    monkeypatch.setattr("triage_agent.triage_issue", fake_triage_issue)

    outcome = make_agent_runner(agent_settings())(job())

    assert calls == [("acme/widgets", 5, True)]
    assert (outcome.category, outcome.priority, outcome.duplicate_of) == ("bug", "high", 7)
    assert outcome.actions == [{"type": "labels", "labels": ["bug", "duplicate"]}]
    assert (outcome.input_tokens, outcome.output_tokens, outcome.cost_usd) == (9000, 400, 0.044)
    assert outcome.source == "claude-opus-5-5"


def test_agent_run_without_a_decision_is_a_failure(monkeypatch):
    def fake_triage_issue(client, github, issue_number, settings, dry_run):
        return TriageResult(issue_number, None, [], steps=12, stopped="max_steps")

    monkeypatch.setattr("triage_agent.triage_issue", fake_triage_issue)

    with pytest.raises(TriageFailed, match="max_steps"):
        make_agent_runner(agent_settings())(job())


def test_apply_actions_writes_labels_before_the_comment(monkeypatch):
    written = []

    class FakeClient:
        def __init__(self, repo, token):
            written.append(("client", repo))

        def add_labels(self, number, labels):
            written.append(("labels", number, labels))

        def add_comment(self, number, body):
            written.append(("comment", number, body))

    monkeypatch.setattr("triage_agent.github.GitHubClient", FakeClient)

    apply_actions(
        "acme/widgets",
        5,
        [{"type": "comment", "body": "Thanks!"}, {"type": "labels", "labels": ["bug"]}],
        "token",
    )

    assert written == [
        ("client", "acme/widgets"),
        ("labels", 5, ["bug"]),
        ("comment", 5, "Thanks!"),
    ]
