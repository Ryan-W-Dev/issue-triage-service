"""Turning a queued job into a triage outcome.

A runner is any function that takes a Job and returns a TriageOutcome. There are
two: a keyword stub that costs nothing, and the real agent from my
issue-triage-agent project. The worker does not know which one it has.
"""

from collections.abc import Callable
from dataclasses import dataclass, field

from triage_service.config import Settings
from triage_service.models import Job


class TriageFailed(Exception):
    """The run finished without a usable decision."""


@dataclass
class TriageOutcome:
    category: str
    priority: str
    summary: str
    source: str
    duplicate_of: int | None = None
    actions: list[dict] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float | None = None


Runner = Callable[[Job], TriageOutcome]

# Checked in order; the first rule with a matching word wins.
_STUB_RULES = [
    ("bug", "high", ["crash", "data loss", "security", "segfault"]),
    ("bug", "medium", ["error", "bug", "broken", "fails", "exception"]),
    ("docs", "low", ["docs", "documentation", "readme", "typo"]),
    ("question", "low", ["how do i", "how to", "question", "?"]),
    ("feature", "low", ["feature", "add support", "would be nice", "request"]),
]


def stub_runner(job: Job) -> TriageOutcome:
    """Classify by keyword. For local demos and tests: no network, no model, no cost."""
    text = f"{job.issue_title}\n{job.issue_body}".lower()
    if not text.strip():
        return TriageOutcome("invalid", "low", "The issue is empty.", source="stub")
    for category, priority, words in _STUB_RULES:
        matched = [word for word in words if word in text]
        if matched:
            return TriageOutcome(
                category,
                priority,
                f"Keyword match on {matched[0]!r}.",
                source="stub",
                actions=[{"type": "labels", "labels": [category]}],
            )
    return TriageOutcome("question", "low", "No keyword matched.", source="stub")


def make_agent_runner(settings: Settings) -> Runner:
    # Imported here so stub mode and the tests never load the model SDK.
    import anthropic
    from triage_agent import Settings as AgentSettings
    from triage_agent import triage_issue
    from triage_agent.github import GitHubClient

    api_key = settings.anthropic_api_key.get_secret_value()
    token = settings.github_token.get_secret_value()
    if not api_key or not token:
        raise RuntimeError("TRIAGE_MODE=agent needs ANTHROPIC_API_KEY and GITHUB_TOKEN")
    client = anthropic.Anthropic(api_key=api_key)
    agent_settings = AgentSettings.from_env()

    def run(job: Job) -> TriageOutcome:
        github = GitHubClient(job.repo, token)
        # Always a dry run: the agent proposes labels and a comment, and nothing is
        # written to GitHub until a person approves the decision through the API.
        result = triage_issue(client, github, job.issue_number, agent_settings, dry_run=True)
        if result.decision is None:
            raise TriageFailed(f"agent stopped without a decision ({result.stopped})")
        return TriageOutcome(
            category=result.decision["category"],
            priority=result.decision["priority"],
            duplicate_of=result.decision["duplicate_of"],
            summary=result.decision["summary"],
            source=agent_settings.model,
            actions=result.actions,
            input_tokens=result.input_tokens,
            output_tokens=result.output_tokens,
            cost_usd=result.cost_usd,
        )

    return run


def make_runner(settings: Settings) -> Runner:
    return make_agent_runner(settings) if settings.triage_mode == "agent" else stub_runner


def apply_actions(repo: str, issue_number: int, actions: list[dict], token: str) -> None:
    """Write an approved decision's labels and comment to GitHub."""
    from triage_agent.github import GitHubClient

    github = GitHubClient(repo, token)
    # Labels first: adding a label twice is harmless, so if the comment then fails
    # and the approval is retried, nothing is duplicated.
    for action in actions:
        if action["type"] == "labels":
            github.add_labels(issue_number, action["labels"])
    for action in actions:
        if action["type"] == "comment":
            github.add_comment(issue_number, action["body"])
