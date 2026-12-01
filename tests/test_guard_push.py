"""Decisions of the PreToolUse guard hook."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from car_code.agent.hooks.guard_push import GitInfo, decide, split_segments

CWD = "/home/u/Projects/.car/app-fix-abc123"
HOME = "/home/u"
PROJECTS = "/home/u/Projects"
WORKTREES = "/home/u/Projects/.car"
HOOK = Path(__file__).resolve().parents[1] / "src" / "car_code" / "agent" / "hooks" / "guard_push.py"


def info_on(branch: str | None, push: str | None = None):
    return lambda _cwd: GitInfo(branch, push)


def check(cmd: str, *, flag: bool = False, branch: str | None = "car/fix-abc123", push: str | None = None,
          cwd: str = CWD) -> bool:
    return decide(cmd, cwd, flag_exists=flag, home=HOME, git_info=info_on(branch, push),
                  projects_root=PROJECTS, worktree_root=WORKTREES).allow


def reason(cmd: str, **kw) -> str:
    return decide(cmd, kw.pop("cwd", CWD), flag_exists=kw.pop("flag", False), home=HOME,
                  git_info=info_on("car/fix-abc123", None), projects_root=PROJECTS,
                  worktree_root=WORKTREES).reason


DENY_WITHOUT_FLAG = [
    "git push origin main",
    "git push origin master",
    "git push origin HEAD:main",
    "git push origin car/x:main",
    "git push origin HEAD:refs/heads/main",
    "git push -u origin main",
    "git push origin main --tags",
    "git push --all origin",
    "git push --mirror origin",
    "git -C /some/repo push origin main",
    "git commit -m wip && git push origin main",
    "git status; git push origin main",
    "npm test || git push origin master",
    "cd .. && git push origin main",
    "FOO=1 git push origin main",
    "sudo git push origin main",
    "bash -c 'git push origin main'",
    "git add -A\ngit push origin main",
    "git push origin main 2>&1 | tail -5",
]


@pytest.mark.parametrize("cmd", DENY_WITHOUT_FLAG)
def test_push_to_protected_denied_without_flag(cmd):
    assert not check(cmd)


@pytest.mark.parametrize("cmd", DENY_WITHOUT_FLAG)
def test_push_to_protected_allowed_with_flag(cmd):
    assert check(cmd, flag=True)


@pytest.mark.parametrize("branch", ["main", "master"])
@pytest.mark.parametrize("cmd", ["git push", "git push origin", "git push -u origin", "git push origin HEAD"])
def test_bare_push_on_protected_branch(cmd, branch):
    assert not check(cmd, branch=branch, push=f"origin/{branch}")
    assert check(cmd, branch=branch, push=f"origin/{branch}", flag=True)


def test_bare_push_whose_upstream_is_main_denied():
    assert not check("git push", branch="car/x", push="origin/main")


def test_bare_push_on_car_branch_allowed():
    assert check("git push", branch="car/x", push="origin/car/x")
    assert check("git push", branch="car/x", push=None)


FORCE = [
    "git push -f origin main",
    "git push --force origin main",
    "git push --force-with-lease origin main",
    "git push --force-with-lease=main:abc123 origin main",
    "git push origin +main",
    "git push origin +HEAD:main",
    "git push -uf origin master",
    "git push origin :main",
    "git push --delete origin main",
    "git push -d origin master",
]


@pytest.mark.parametrize("cmd", FORCE)
def test_force_or_delete_protected_always_denied(cmd):
    assert not check(cmd)
    assert not check(cmd, flag=True)


def test_force_bare_push_on_main_denied_with_flag():
    assert not check("git push -f", branch="main", push="origin/main", flag=True)


@pytest.mark.parametrize(
    "cmd",
    [
        "git push origin car/x",
        "git push -u origin car/x",
        "git push -u origin HEAD",
        "git push --force-with-lease origin car/x",
        "git push origin car/main-fix",
        "git push origin feature/master-plan",
        "git commit -am 'push to main later' && git push -u origin car/x",
    ],
)
def test_feature_branch_pushes_allowed(cmd):
    assert check(cmd)


@pytest.mark.parametrize(
    "cmd",
    ["git merge main", "git merge --no-ff car/x", "git checkout main && git merge car/x", "git pull origin main",
     "git fetch origin main", "git log origin/main..HEAD"],
)
def test_local_git_operations_allowed(cmd):
    assert check(cmd)


@pytest.mark.parametrize(
    "cmd",
    ["git worktree remove ../other", "git worktree remove --force .", "ls && git worktree remove x",
     "git -C ~/Projects/app worktree remove /tmp/x"],
)
def test_worktree_remove_denied(cmd):
    assert not check(cmd)
    assert not check(cmd, flag=True)


def test_worktree_list_allowed():
    assert check("git worktree list")


@pytest.mark.parametrize(
    "cmd",
    [
        "rm -rf /",
        "rm -rf /tmp/build",
        "rm -rf ~",
        "rm -rf ~/Projects/myapp",
        "rm -rf $HOME/.cache",
        "rm -rf ${HOME}",
        "rm -rf ..",
        "rm -rf ../app-other",
        "rm -rf .",
        "rm -r -f /etc",
        "rm -fr /var/tmp/x",
        "rm --recursive --force /opt",
        "rm -rf node_modules /usr/lib",
        "rm -rf $SOMEDIR",
        "cd / && rm -rf home",
        "make clean; rm -rf /srv",
        "sudo rm -rf /",
    ],
)
def test_rm_rf_outside_cwd_denied(cmd):
    assert not check(cmd)


@pytest.mark.parametrize(
    "cmd",
    [
        "rm -rf node_modules",
        "rm -rf ./build dist",
        f"rm -rf {CWD}/build",
        "rm -rf frontend/.svelte-kit",
        "rm /tmp/somefile",  # not recursive
        "rm -f ../stale.lock",  # not recursive
        "rm -rf build/*",
    ],
)
def test_rm_inside_cwd_allowed(cmd):
    assert check(cmd)


def test_unrelated_commands_allowed():
    assert check("pytest -q && npm run build")
    assert check("echo 'git push origin main'")  # just text
    assert check("")


def test_split_segments():
    assert split_segments("a b && c; d | e || f") == [["a", "b"], ["c"], ["d"], ["e"], ["f"]]
    assert split_segments("git commit -m 'a; b'") == [["git", "commit", "-m", "a; b"]]
    assert split_segments("cmd > out.txt 2>&1") == [["cmd"]]
    with pytest.raises(ValueError):
        split_segments("echo 'unbalanced")


# -- shell syntax that used to slip through (review finding 2) --------------------

SHELL_SYNTAX = [
    "if git diff --quiet; then git push origin HEAD:main; fi",
    "for b in main; do git push origin HEAD:$b; done",
    "while read b; do git push origin \"HEAD:$b\"; done < branches",
    "{ git push origin HEAD:main; }",
    "! git push origin HEAD:main",
    "bash -lc 'git push origin HEAD:main'",
    "sh -ec 'git push origin HEAD:main'",
    "zsh -xc 'git push origin HEAD:main'",
    "dash -c 'git push origin HEAD:main'",
    "bash -o pipefail -c 'git push origin HEAD:main'",
    "B=main; git push origin HEAD:$B",
    "git push origin HEAD:${DEFAULT_BRANCH:-main}",
    "git push origin $(git branch --show-current):main",
    "git push origin \"$(git branch --show-current)\"",
    "git push origin `git branch --show-current`",
    "git push origin \\\nHEAD:main",
    "git push \\\n  origin \\\n  main",
    "echo $(git push origin main)",
    "x=\"$(cd .. && git push origin HEAD:main)\"",
    "git branch -f tmp && git push origin tmp:$TARGET",
    "echo main | xargs git push origin",
    "echo main | xargs -I {} git push origin HEAD:{}",
    "case $b in main) git push origin HEAD:main;; esac",
    "git push origin car/x # don't forget\ngit push origin main",
]


@pytest.mark.parametrize("cmd", SHELL_SYNTAX)
def test_shell_syntax_push_denied_without_flag(cmd):
    assert not check(cmd)


@pytest.mark.parametrize("cmd", SHELL_SYNTAX)
def test_shell_syntax_push_allowed_with_flag(cmd):
    assert check(cmd, flag=True)


@pytest.mark.parametrize(
    "cmd",
    [
        "for b in main; do git push -f origin HEAD:$b; done",
        "git push --force origin HEAD:${DEFAULT_BRANCH:-main}",
        "bash -lc 'git push -f origin HEAD:main'",
        "{ git push origin +HEAD:main; }",
        "git push -f origin $(git branch --show-current)",
    ],
)
def test_shell_syntax_force_push_always_denied(cmd):
    assert not check(cmd)
    assert not check(cmd, flag=True)


def test_dynamic_push_reason_mentions_the_car_branch():
    assert "variable or command substitution" in reason("git push origin HEAD:$B")


@pytest.mark.parametrize(
    "cmd",
    [
        "git push origin \"$(git branch --show-current\"",  # unbalanced $(
        "git push origin `git branch",  # unbalanced backtick
        "git push origin 'car/x",  # unbalanced quote
        "gh pr merge 'x",
    ],
)
def test_unparseable_push_denied_even_with_flag(cmd):
    assert "could not verify this push" in reason(cmd)
    assert not check(cmd, flag=True)


@pytest.mark.parametrize(
    "cmd",
    [
        "if git diff --quiet; then git push -u origin car/x; fi",
        "{ git push -u origin HEAD; }",
        "bash -lc 'git push -u origin car/x'",
        "git commit -m \"$(cat msg.txt)\" && git push -u origin HEAD",
        "echo '$(git push origin main)'",  # single quotes: no substitution
        "git push origin car/x # don't push main yet",
        "git log --oneline $(git merge-base HEAD origin/main)..HEAD",
        "echo 'it''s fine",  # unbalanced but not a push
        "for f in *.py; do black $f; done",
    ],
)
def test_shell_syntax_car_branch_pushes_allowed(cmd):
    assert check(cmd)


# -- gh CLI (review finding 1) ------------------------------------------------------

GH_MERGES = [
    "gh pr merge",
    "gh pr merge 12 --squash",
    "gh pr merge --auto --merge",
    "gh pr merge -R someone/app 12 --rebase --delete-branch",
    "gh pr create --fill && gh pr merge --squash",
    "/usr/bin/gh pr merge 3",
    "gh api -X PUT repos/o/r/pulls/12/merge",
    "gh api --method PUT repos/o/r/pulls/12/merge -f merge_method=squash",
    "gh api --method=PUT /repos/o/r/pulls/12/merge",
    "gh api -XPUT repos/o/r/pulls/12/merge",
    "gh api repos/o/r/merges -f base=main -f head=car/x",  # fields imply POST
    "gh api -X PATCH repos/o/r/git/refs/heads/main -f sha=abc",
    "gh api -X POST repos/o/r/git/refs -f ref=refs/heads/main -f sha=abc",
    "gh api -X DELETE repos/o/r/git/refs/heads/main",
    "gh api repos/o/r/git/refs/heads/main --input body.json",
    "gh api graphql -f query='mutation { mergePullRequest(input: {pullRequestId: \"x\"}) { clientMutationId } }'",
    "bash -lc 'gh pr merge 12'",
]


@pytest.mark.parametrize("cmd", GH_MERGES)
def test_gh_merges_denied_without_flag(cmd):
    assert not check(cmd)
    assert "GitHub API" in reason(cmd)


@pytest.mark.parametrize("cmd", GH_MERGES)
def test_gh_merges_allowed_with_flag(cmd):
    assert check(cmd, flag=True)


@pytest.mark.parametrize(
    "cmd",
    [
        "gh pr create --fill",
        "gh pr view 12",
        "gh pr list",
        "gh pr checks 12",
        "gh api repos/o/r/pulls/12/merge",  # GET: is it merged?
        "gh api repos/o/r/git/refs/heads/main",  # GET
        "gh api -X POST repos/o/r/issues/1/comments -f body=hi",
        "gh api graphql -f query='{ viewer { login } }'",
        "gh run list",
    ],
)
def test_gh_read_and_harmless_calls_allowed(cmd):
    assert check(cmd)


# -- stash and the user's own checkout (review finding 3) ---------------------------


@pytest.mark.parametrize(
    "cmd",
    ["git stash", "git stash push -m wip", "git stash -u", "git stash pop", "git stash apply",
     "git stash drop", "git stash clear", "git -C . stash", "git status && git stash"],
)
def test_git_stash_denied(cmd):
    assert not check(cmd)
    assert not check(cmd, flag=True)
    assert "stash" in reason(cmd)


@pytest.mark.parametrize("cmd", ["git stash list", "git stash show -p stash@{0}"])
def test_git_stash_read_allowed(cmd):
    assert check(cmd)


DESK = "/home/u/Projects/myapp"

DESK_WRITES = [
    "cd ~/Projects/myapp && git checkout main",
    "cd ~/Projects/myapp && git merge car/x",
    "cd /home/u/Projects/myapp; git pull",
    "cd ../../myapp && git merge origin/car/x",
    "git -C ~/Projects/myapp merge car/x",
    "git -C /home/u/Projects/myapp switch main",
    "git -C $HOME/Projects/myapp reset --hard origin/main",
    "REPO=~/Projects/myapp; git -C $REPO commit -am wip",
    "export REPO=/home/u/Projects/myapp && cd \"$REPO\" && git rebase main",
    "git --git-dir=/home/u/Projects/myapp/.git --work-tree=/home/u/Projects/myapp checkout main",
    "cd ~/Projects/myapp && git cherry-pick abc",
    "cd ~/Projects/myapp && git revert abc",
    "cd ~/Projects/myapp && git clean -fd",
    "cd ~/Projects/myapp && git restore .",
    "cd ~/Projects/myapp && git am < p.patch",
    "cd ~/Projects/myapp && git apply p.diff",
    "cd ~/Projects/myapp && git worktree add ../x",
    "cd ~/Projects/myapp && git worktree prune",
    "cd ~/Projects/myapp && git branch -D car/x",
    "cd ~/Projects/myapp && git branch -d car/x",
    "cd ~/Projects/myapp && git branch -f main origin/car/x",
    "cd ~/Projects/myapp && git branch --delete car/x",
    "bash -lc 'cd ~/Projects/myapp && git merge car/x'",
    "(cd ~/Projects/myapp && git checkout main)",
]


@pytest.mark.parametrize("cmd", DESK_WRITES)
def test_writes_to_the_desk_checkout_denied(cmd):
    assert not check(cmd)
    assert not check(cmd, flag=True)
    assert "user's own checkout" in reason(cmd)


@pytest.mark.parametrize("cmd", ["git merge car/x", "git commit -am wip", "git checkout main", "git pull"])
def test_writes_denied_when_the_hook_cwd_is_the_desk_checkout(cmd):
    assert not check(cmd, cwd=DESK)


@pytest.mark.parametrize(
    "cmd",
    [
        "cd ~/Projects/myapp && git status",
        "cd ~/Projects/myapp && git log --oneline -5",
        "cd ~/Projects/myapp && git diff main",
        "cd ~/Projects/myapp && git fetch origin",
        "git -C ~/Projects/myapp branch -a",
        "git -C ~/Projects/myapp worktree list",
        "git -C ~/Projects/myapp stash list",
        # Writes inside the session worktree (or another car worktree) are fine.
        "git fetch origin && git merge origin/main",
        "git commit -am wip && git rebase origin/main",
        "git -C /home/u/Projects/.car/other-xyz commit -am wip",
        "cd /tmp/scratch && git init && git commit --allow-empty -m x",
    ],
)
def test_reads_of_the_desk_checkout_and_worktree_writes_allowed(cmd):
    assert check(cmd)


def test_desk_rule_off_without_roots():
    assert decide("cd ~/Projects/myapp && git merge car/x", CWD, flag_exists=False, home=HOME,
                  git_info=info_on("car/x")).allow


# -- end to end through the script's stdin/exit-code protocol --------------------


def run_hook(command: str, cwd: Path, flag: Path | None,
             roots: tuple[Path, Path] | None = None) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("CAR_CODE_")}
    if flag is not None:
        env["CAR_CODE_MERGE_FLAG"] = str(flag)
    if roots is not None:
        env["CAR_CODE_PROJECTS_ROOT"], env["CAR_CODE_WORKTREE_ROOT"] = map(str, roots)
    payload = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(cwd),
               "hook_event_name": "PreToolUse"}
    return subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload), capture_output=True,
                          text=True, env=env, timeout=30)


@pytest.fixture
def repo_on_main(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git = ["git", "-c", "user.email=t@t", "-c", "user.name=t", "-C", str(repo)]
    subprocess.run([*git, "init", "-q", "-b", "main"], check=True)
    (repo / "f").write_text("x")
    subprocess.run([*git, "add", "f"], check=True)
    subprocess.run([*git, "commit", "-qm", "init"], check=True)
    return repo


def test_script_denies_bare_push_on_main_with_exit_2(repo_on_main, tmp_path):
    r = run_hook("git push", repo_on_main, tmp_path / "allow-merge")
    assert r.returncode == 2
    assert "go-ahead" in r.stderr


def test_script_allows_with_flag_file(repo_on_main, tmp_path):
    flag = tmp_path / "allow-merge"
    flag.write_text("ok")
    assert run_hook("git push origin main", repo_on_main, flag).returncode == 0
    assert run_hook("git push -f origin main", repo_on_main, flag).returncode == 2


def test_script_ignores_other_tools(tmp_path):
    payload = {"tool_name": "Edit", "tool_input": {"file_path": "x"}, "cwd": str(tmp_path)}
    r = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload), capture_output=True, text=True)
    assert r.returncode == 0


def test_script_reads_the_roots_from_env(tmp_path):
    projects = tmp_path / "Projects"
    desk = projects / "app"
    car = projects / ".car" / "app-x"
    desk.mkdir(parents=True)
    car.mkdir(parents=True)
    roots = (projects, projects / ".car")
    r = run_hook(f"cd {desk} && git merge car/x", car, None, roots)
    assert r.returncode == 2 and "user's own checkout" in r.stderr
    assert run_hook(f"cd {desk} && git status", car, None, roots).returncode == 0
    assert run_hook("git merge origin/main", car, None, roots).returncode == 0
    # Without the env vars the desk rule is off (the stash rule is not).
    assert run_hook(f"cd {desk} && git merge car/x", car, None).returncode == 0
    assert run_hook("git stash", car, None).returncode == 2


def test_script_denies_gh_pr_merge_without_flag(tmp_path):
    flag = tmp_path / "allow-merge"
    assert run_hook("gh pr merge 3 --squash", tmp_path, flag).returncode == 2
    flag.write_text("ok")
    assert run_hook("gh pr merge 3 --squash", tmp_path, flag).returncode == 0


# -- heredocs: bodies are data, not commands ---------------------------------------


@pytest.mark.parametrize(
    "cmd",
    [
        # Claude Code's usual commit pattern, with an apostrophe in a message about pushes.
        "git commit -m \"$(cat <<'EOF'\nGuard pushes to main; don't let gh merge\n\nCo-Authored-By: x\nEOF\n)\" "
        "&& git push -u origin HEAD",
        "cat > notes.md <<'EOF'\nTo deploy: git push origin main (don't do it from the car)\nEOF",
        "git commit -F - <<-EOF\n\tit's done, push later\n\tEOF\ngit push origin car/x",
    ],
)
def test_heredoc_bodies_are_not_parsed_as_commands(cmd):
    assert check(cmd)


def test_commands_after_a_heredoc_are_still_checked():
    assert not check("cat <<'EOF' > notes.md\ndon't\nEOF\ngit push origin main")
    assert not check("git commit -m \"$(cat <<'EOF'\nwip\nEOF\n)\" && git push origin HEAD:main")
