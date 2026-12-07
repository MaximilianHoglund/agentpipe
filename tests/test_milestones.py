"""Milestone releases against real git repos (a local bare origin) and an in-memory GitHub."""

import subprocess
from pathlib import Path

import pytest

from agentpipe import milestones
from agentpipe.config import Agent, Config, Milestone, Target
from agentpipe.pipeline import RELEASE_KEY, Pipeline
from agentpipe.status import Status

from test_pipeline import FakeGitHub


class ReleasingGitHub(FakeGitHub):
    def __init__(self):
        super().__init__()
        self.releases = []

    def create_release(self, tag, title, notes, assets):
        self.releases.append((tag, title, notes, assets))


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


def write(repo: Path, rel: str, text: str) -> None:
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


@pytest.fixture
def repo(tmp_path: Path):
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    work = tmp_path / "work"
    git(tmp_path, "clone", "-q", str(origin), str(work))
    git(work, "config", "user.email", "t@example.com")
    git(work, "config", "user.name", "t")
    write(work, "README.md", "x\n")
    git(work, "add", ".")
    git(work, "commit", "-qm", "init")
    git(work, "push", "-q", "origin", "HEAD:main")
    git(work, "checkout", "-qb", "dev")
    write(work, "openspec/changes/a/tasks.md", "- [ ] 1.1 x\n")
    write(work, "openspec/changes/b/tasks.md", "- [ ] 1.1 y\n")
    git(work, "add", ".")
    git(work, "commit", "-qm", "specs")
    write(work, "openspec/changes/a/tasks.md", "- [x] 1.1 x\n")
    git(work, "commit", "-qam", "Tick a/1.1 in tasks.md")
    cut = git(work, "rev-parse", "HEAD").strip()
    write(work, "later.txt", "work for the next milestone\n")
    git(work, "add", ".")
    git(work, "commit", "-qm", "later work")
    git(work, "push", "-q", "origin", "HEAD:dev")
    return tmp_path, work, origin, cut


def make(tmp_path: Path, work: Path, test: str = "exit 0") -> tuple[Pipeline, ReleasingGitHub]:
    target = Target("t", work, "o/r", "dev", ["a", "b"], ".", test, "", [], tmp_path / "pipe",
                    release_branch="main",
                    milestones=[Milestone("m1", "Milestone 1", ["a"]), Milestone("m2", "Milestone 2", ["b"])])
    agent = Agent("m", 1, [])
    cfg = Config({"t": target}, "claude", "gh", {"planner": agent, "implementer": agent, "reviewer": agent})
    gh = ReleasingGitHub()
    p = Pipeline(cfg, target, gh=gh, log=lambda m: None)
    p.refresh_base()
    return p, gh


def release(p: Pipeline) -> bool:
    p.check_milestones()
    job = p.jobs.pop(RELEASE_KEY, None)
    if job:
        job.future.result()
    return job is not None


def test_next_due_goes_in_order(tmp_path):
    write(tmp_path, "openspec/changes/a/tasks.md", "- [x] 1.1 x\n")
    write(tmp_path, "openspec/changes/b/tasks.md", "- [ ] 1.1 y\n")
    write(tmp_path, "openspec/changes/archive/2026-11-01-c/tasks.md", "- [x] 1.1 z\n")
    ms = [Milestone("m1", "", ["a"]), Milestone("m2", "", ["b"]), Milestone("m3", "", ["c"])]
    assert milestones.next_due(ms, set(), tmp_path).tag == "m1"
    assert milestones.next_due(ms, {"m1"}, tmp_path) is None  # m2 open; m3 waits its turn
    assert milestones.next_due(ms, {"m1", "m2"}, tmp_path).tag == "m3"  # archived counts as done


def test_rank_puts_earlier_milestones_first():
    ms = [Milestone("m1", "", ["b", "c"]), Milestone("m2", "", ["a"])]
    ranks = {c: milestones.rank(ms, c) for c in ("a", "b", "c", "loose", "ticket")}
    assert ranks == {"ticket": -1, "b": 0, "c": 0, "a": 1, "loose": 2}
    keys = ["a/1.1", "loose/1.1", "c/2.1", "b/1.2", "ticket/7"]
    assert sorted(keys, key=lambda k: milestones.rank(ms, k.split("/")[0])) == \
        ["ticket/7", "c/2.1", "b/1.2", "a/1.1", "loose/1.1"]


def test_only_unblocking_tickets_jump_the_queue():
    ms = [Milestone("m1", "", ["b"]), Milestone("m2", "", ["a"])]
    assert milestones.ticket_rank(ms, "a", True) == -1
    # Other tickets go after their origin milestone's tasks and before the next milestone's.
    assert milestones.rank(ms, "b") < milestones.ticket_rank(ms, "b", False) < milestones.rank(ms, "a")
    assert milestones.rank(ms, "a") < milestones.ticket_rank(ms, "a", False) < milestones.rank(ms, "loose")
    assert milestones.ticket_rank(ms, None, False) == milestones.ticket_rank(ms, "b", False)


def test_released_milestones_tickets_wait_for_the_next_step():
    ms = [Milestone("m1", "", ["b"]), Milestone("m2", "", ["a"]), Milestone("m3", "", ["c"])]
    done = {"m1"}
    # m1 is out: its tickets, and tickets with no known origin, go after m2's tasks, before m3's.
    for origin in ("b", None):
        r = milestones.ticket_rank(ms, origin, False, done)
        assert milestones.rank(ms, "a") < r < milestones.rank(ms, "c")
        assert r == milestones.ticket_rank(ms, "a", False, done)
    # Tickets of later or unlisted work keep their place, and unblocking ones still go first.
    assert milestones.ticket_rank(ms, "c", False, done) == milestones.ticket_rank(ms, "c", False)
    assert milestones.ticket_rank(ms, "loose", False, done) > milestones.rank(ms, "loose")
    assert milestones.ticket_rank(ms, "b", True, done) == -1
    # Everything released: tickets rank with work in no milestone.
    assert milestones.ticket_rank(ms, "b", False, {"m1", "m2", "m3"}) == len(ms) + 0.5


def test_priority_tasks_go_after_unblocking_tickets_only():
    ms = [Milestone("m1", "", ["b"])]
    assert milestones.ticket_rank(ms, None, True) < milestones.PRIORITY_RANK < milestones.rank(ms, "b")
    assert milestones.PRIORITY_RANK < milestones.ticket_rank(ms, "b", False)


def test_filed_from_reads_the_pipeline_footer():
    from agentpipe.tickets import filed_from
    assert filed_from("x\n_Filed by the pipeline from the implementer of strategy-rules/3.4 (#203).") \
        == "strategy-rules/3.4"
    assert filed_from("_Filed by the pipeline from the reviewer of ticket/361._") == "ticket/361"
    assert filed_from("_Filed by the pipeline from the implementer of combat-simulation/2.1b.") \
        == "combat-simulation/2.1b"
    assert filed_from("a ticket Max wrote") is None


def test_release_merges_the_cut_commit_into_main_and_tags_it(repo):
    tmp_path, work, origin, cut = repo
    p, gh = make(tmp_path, work)
    assert release(p)
    assert "m1" in p.git.remote_tags()
    git(work, "fetch", "-q", "origin", "--tags")
    main_files = git(work, "ls-tree", "-r", "--name-only", "origin/main")
    assert "openspec/changes/a/tasks.md" in main_files
    assert "later.txt" not in main_files  # work after the milestone stays on dev
    assert git(work, "rev-parse", "m1^{commit}") == git(work, "rev-parse", "origin/main")
    git(work, "merge-base", "--is-ancestor", cut, "origin/main")
    assert [r[0] for r in gh.releases] == ["m1"]
    assert "`a`" in gh.releases[0][2]
    assert not release(p)  # tagged already; m2 isn't done


def test_failed_gate_files_one_issue_and_retries_dev_head_once(repo):
    tmp_path, work, origin, cut = repo
    p, gh = make(tmp_path, work, test="exit 1")
    assert release(p)
    issues = [i for i in gh.issues.values() if "release blocked" in i["title"]]
    assert len(issues) == 1 and Status.NEEDS_DECISION.label in issues[0]["labels"]
    assert release(p)  # dev head differs from the cut commit, so it is tried too
    assert len([i for i in gh.issues.values() if "release blocked" in i["title"]]) == 1
    assert len(gh.comments(issues[0]["number"])) == 1
    assert not release(p)  # nothing new to try until dev moves
    assert "m1" not in p.git.remote_tags() and not gh.releases


def test_milestones_require_a_distinct_release_branch(tmp_path):
    from agentpipe.config import load
    cfg = tmp_path / "p.toml"
    cfg.write_text('[agents.planner]\nmodel="m"\n[agents.implementer]\nmodel="m"\n[agents.reviewer]\nmodel="m"\n'
                   '[targets.x]\nrepo_root="."\ngithub_repo="o/r"\ntest="t"\nbase="dev"\n'
                   '[[targets.x.milestones]]\ntag="m1"\nchanges=["a"]\n', encoding="utf-8")
    with pytest.raises(ValueError, match="release_branch"):
        load(cfg)


def test_a_milestone_does_not_wait_for_its_own_play_tasks(tmp_path: Path):
    write(tmp_path, "openspec/changes/a/tasks.md", "- [x] 1.1 x\n- [ ] 1.2 play it\n")
    m = Milestone("step-1", "Step 1", ["a"], play=["a/1.2"])
    assert milestones.next_due([m], set(), tmp_path) is m
    assert milestones.next_due([Milestone("step-1", "Step 1", ["a"])], set(), tmp_path) is None
    assert milestones.play_tags([m]) == {"a/1.2": "step-1"}


def test_a_milestone_does_not_wait_for_deferred_tasks(tmp_path: Path):
    write(tmp_path, "openspec/changes/a/tasks.md", "- [x] 1.1 x\n- [ ] 1.2 needs the laptop\n")
    m = Milestone("step-1", "Step 1", ["a"], deferred=["a/1.2"])
    assert milestones.next_due([m], set(), tmp_path) is m
    assert milestones.play_tags([m]) == {}  # deferred tasks don't wait for the release


def test_a_milestone_waits_for_its_open_tickets(tmp_path: Path):
    write(tmp_path, "openspec/changes/a/tasks.md", "- [x] 1.1 x\n")
    m = Milestone("play-1", "Playtest", ["a"], tickets=[7, 9])
    assert milestones.next_due([m], set(), tmp_path, {9}) is None
    assert milestones.next_due([m], set(), tmp_path, {3}) is m  # another milestone's ticket
    assert milestones.next_due([m], set(), tmp_path) is m


def test_tickets_load_from_the_config(tmp_path: Path):
    from agentpipe.config import load
    cfg = tmp_path / "p.toml"
    cfg.write_text('[agents.planner]\nmodel="m"\n[agents.implementer]\nmodel="m"\n[agents.reviewer]\nmodel="m"\n'
                   '[targets.x]\nrepo_root="."\ngithub_repo="o/r"\ntest="t"\nbase="dev"\nrelease_branch="main"\n'
                   '[[targets.x.milestones]]\ntag="m1"\nchanges=["a"]\ntickets=[12, 34]\n', encoding="utf-8")
    assert load(cfg).targets["x"].milestones[0].tickets == [12, 34]


def test_a_milestone_with_tickets_waits_for_them_and_is_cut_at_dev_head(repo):
    tmp_path, work, origin, cut = repo
    p, gh = make(tmp_path, work)
    n = gh.add("a fix the playtest needs", Status.PENDING_IMPLEMENTATION)
    p.t.milestones[0].tickets = [n]
    assert not release(p)  # its ticket is open
    gh.issues[n]["state"] = "CLOSED"
    assert release(p)
    git(work, "fetch", "-q", "origin", "--tags")
    # The ticket merged after the last tick, so the release takes dev's head, not the tick commit.
    assert "later.txt" in git(work, "ls-tree", "-r", "--name-only", "origin/main")


def test_schedule_starts_a_due_release_without_waiting_for_a_sync(repo):
    # Max, 2026-11-10: step-1 waited ~13 min because only a sync's check could start it.
    tmp_path, work, origin, cut = repo
    p, gh = make(tmp_path, work)
    p.schedule()
    job = p.jobs.pop(RELEASE_KEY, None)
    assert job is not None
    job.future.result()
    assert gh.releases and gh.releases[0][0] == "m1"


def test_schedule_starts_no_release_while_an_exclusive_hold_is_on(repo):
    tmp_path, work, origin, cut = repo
    p, gh = make(tmp_path, work)
    p.exclusive_work = lambda issues: {"b/1.1"}
    p.schedule()
    assert RELEASE_KEY not in p.jobs


def test_a_machine_that_doesnt_cut_releases_logs_a_due_one_once_and_starts_nothing(repo):
    # arpg on the laptop, 2026-11-15: no GPU for the frame-rate test and no Windows export, so
    # step-2-gear failed 8 times in 3 h, one try per merge, until pipewatch stopped the dispatcher.
    tmp_path, work, origin, cut = repo
    p, gh = make(tmp_path, work)
    p.t.cut_releases = False
    logs = []
    p._log = logs.append
    assert not release(p) and not release(p)
    p.schedule()
    assert RELEASE_KEY not in p.jobs and not gh.releases
    said = [m for m in logs if "doesn't cut releases" in m]
    assert len(said) == 1 and cut[:8] in said[0]
    assert "m1" not in git(origin, "tag").split()


def test_cut_releases_is_read_per_machine(tmp_path):
    cfg = tmp_path / "p.toml"
    cfg.write_text(f'''
[agents.planner]
model = "m"
[agents.implementer]
model = "m"
[agents.reviewer]
model = "m"
[targets.t]
repo_root = "{tmp_path.as_posix()}"
github_repo = "o/r"
base = "dev"
test = "exit 0"
release_branch = "main"
milestones = [{{ tag = "m1", changes = ["a"] }}]
[machines.here]
hostnames = ["x"]
targets = ["t"]
[machines.here.target.t]
cut_releases = false
''', encoding="utf-8")
    import os
    from agentpipe import config as config_mod
    os.environ["AGENTPIPE_MACHINE"] = "here"
    try:
        assert config_mod.load(cfg).targets["t"].cut_releases is False
    finally:
        del os.environ["AGENTPIPE_MACHINE"]
