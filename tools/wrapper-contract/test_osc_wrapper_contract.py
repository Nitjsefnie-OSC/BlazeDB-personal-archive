#!/usr/bin/env python3
"""Contract test for the shared manual CI wrappers.

For each wrapper (osc-preflight.yml, osc-adv-storage-checklist.yml) the
"Clone and check out the requested ref" step's run block is extracted and
executed verbatim against a local fixture remote (only the clone URL is
substituted), asserting the exact-ref contract:

  1. A unique refs/remotes/origin/<name> branch input resolves. The rejected
     shape `git checkout --detach "$TARGET_REF"` DWIM-collides with --detach
     and fails for such inputs.
  2. Option-like inputs (leading '-') are rejected before any git invocation
     consumes them. The rejected wrapper silently detaches default main for
     the input `--no-guess`.
  3. A dirty post-checkout tree is a hard failure. The rejected wrapper only
     logs PROVENANCE_DIRTY.

Also asserted: exact 40-char SHA / refs/heads/<name> / refs/tags/<name>
resolution, rejection of zero matches and of multiple distinct commit
matches, detached HEAD, and requested-ref / resolved-SHA / tree / subject
provenance lines on every accepted case.
"""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WRAPPERS = [
    ROOT / ".github" / "workflows" / "osc-preflight.yml",
    ROOT / ".github" / "workflows" / "osc-adv-storage-checklist.yml",
]
CLONE_EXPR = '"${{ github.server_url }}/${{ github.repository }}.git"'
STEP_NAME = "- name: Clone and check out the requested ref"
REAL_GIT = shutil.which("git") or "/usr/bin/git"


def git(*args, cwd=None, check=True):
    return subprocess.run(
        [REAL_GIT, *args], cwd=cwd, check=check, capture_output=True, text=True
    )


def commit(repo, message):
    git(
        "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "-q", "-m", message, cwd=repo,
    )


def build_fixture(base):
    """A remote whose clone has: main at A; origin-only branch
    candidate/contract-probe at B; tag v1-contract at A; tag+branch dup-same
    both at B; tag dup-diff at A with branch dup-diff at B (ambiguous)."""
    src = base / "fixture-src"
    src.mkdir()
    git("init", "-q", "-b", "main", cwd=src)
    (src / "content.txt").write_text("base\n")
    git("add", "content.txt", cwd=src)
    commit(src, "fixture main commit")
    a = git("rev-parse", "HEAD", cwd=src).stdout.strip()
    tree_a = git("rev-parse", "HEAD^{tree}", cwd=src).stdout.strip()
    git("tag", "v1-contract", a, cwd=src)
    git("tag", "dup-diff", a, cwd=src)
    git("checkout", "-q", "-b", "candidate/contract-probe", cwd=src)
    (src / "content.txt").write_text("candidate\n")
    git("add", "content.txt", cwd=src)
    commit(src, "fixture candidate commit")
    b = git("rev-parse", "HEAD", cwd=src).stdout.strip()
    tree_b = git("rev-parse", "HEAD^{tree}", cwd=src).stdout.strip()
    git("branch", "dup-same", b, cwd=src)
    git("tag", "dup-same", b, cwd=src)
    git("branch", "dup-diff", b, cwd=src)
    git("checkout", "-q", "main", cwd=src)
    remote = base / "fixture-remote.git"
    git("clone", "-q", "--bare", str(src), str(remote))
    return {
        "remote": str(remote), "A": a, "B": b,
        "treeA": tree_a, "treeB": tree_b,
        "subjA": "fixture main commit", "subjB": "fixture candidate commit",
    }


def make_block(path, remote):
    lines = path.read_text().splitlines()
    matches = [i for i, l in enumerate(lines) if l.strip() == STEP_NAME]
    if len(matches) != 1:
        raise AssertionError(f"{path.name}: expected exactly 1 checkout step, found {len(matches)}")
    run_idx = None
    for j in range(matches[0] + 1, len(lines)):
        s = lines[j].strip()
        if s.startswith("- name:"):
            break
        if s == "run: |":
            run_idx = j
            break
    if run_idx is None:
        raise AssertionError(f"{path.name}: checkout step has no 'run: |' block")
    indent = len(lines[run_idx]) - len(lines[run_idx].lstrip())
    body = []
    for k in range(run_idx + 1, len(lines)):
        ln = lines[k]
        if ln.strip() == "":
            body.append("")
            continue
        ci = len(ln) - len(ln.lstrip())
        if ci <= indent:
            break
        body.append(ln[indent + 2:])
    block = "\n".join(body) + "\n"
    if CLONE_EXPR not in block:
        raise AssertionError(f"{path.name}: clone expression not found in checkout block")
    return block.replace(CLONE_EXPR, f'"{remote}"')


def assert_rg_provisioning_before_project_commands(path):
    lines = path.read_text().splitlines()
    install = [i for i, line in enumerate(lines) if line.strip() == "sudo apt-get install -y ripgrep"]
    verify = [i for i, line in enumerate(lines) if line.strip() == "command -v rg"]
    preflight = [i for i, line in enumerate(lines) if line.strip() == "./Scripts/preflight.sh"]
    tier0 = [i for i, line in enumerate(lines) if line.strip() == "./dev tier0"]
    assert len(install) == 1, f"{path.name}: expected exactly one ripgrep provisioning command"
    assert len(verify) == 1, f"{path.name}: expected exactly one ripgrep presence check"
    assert len(preflight) == 1, f"{path.name}: expected exactly one preflight command"
    assert len(tier0) == 1, f"{path.name}: expected exactly one tier0 command"
    assert install[0] < verify[0] < preflight[0] < tier0[0], (
        f"{path.name}: ripgrep provisioning/presence check must precede both project commands"
    )


def run_case(block, target, dirty_shim, case_dir):
    work = case_dir / "work"
    work.mkdir()
    env = os.environ.copy()
    env["TARGET_REF"] = target
    env["GIT_CONFIG_GLOBAL"] = str(case_dir / "gitconfig")
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    if dirty_shim:
        shim_dir = case_dir / "shim"
        shim_dir.mkdir()
        shim = shim_dir / "git"
        shim.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = "status" ]; then\n'
            '  echo " M contract-dirty-marker"\n'
            "  exit 0\n"
            "fi\n"
            f'exec "{REAL_GIT}" "$@"\n'
        )
        shim.chmod(0o755)
        env["PATH"] = f"{shim_dir}{os.pathsep}{env['PATH']}"
    return subprocess.run(
        ["bash", "-c", block], cwd=work, env=env, capture_output=True, text=True
    )


def cases(fx):
    a, b = fx["A"], fx["B"]
    # (name, target_ref, expect_success, expected_head, dirty_shim)
    return [
        ("accept-exact-sha", b, True, b, False),
        ("accept-remote-branch-bare", "candidate/contract-probe", True, b, False),
        ("accept-remote-branch-fullref", "refs/remotes/origin/candidate/contract-probe", True, b, False),
        ("accept-local-branch-fullref", "refs/heads/main", True, a, False),
        ("accept-tag-fullref", "refs/tags/v1-contract", True, a, False),
        ("accept-tag-bare", "v1-contract", True, a, False),
        ("accept-same-commit-multi-match", "dup-same", True, b, False),
        ("accept-default-branch-bare", "main", True, a, False),
        ("reject-option-no-guess", "--no-guess", False, None, False),
        ("reject-option-short", "-x", False, None, False),
        ("reject-no-match", "no-such-ref-contract", False, None, False),
        ("reject-ambiguous-distinct-commits", "dup-diff", False, None, False),
        ("reject-dirty-tree", b, False, None, True),
    ]


def evaluate(fx, label, res, case_dir, target, expect_ok, expect_head):
    if not expect_ok:
        if res.returncode == 0:
            return (f"{label}: expected nonzero exit, got 0; "
                    f"stdout tail: {res.stdout.strip()[-300:]!r}")
        return None
    if res.returncode != 0:
        return (f"{label}: expected exit 0, got {res.returncode}; "
                f"stderr tail: {res.stderr.strip()[-300:]!r}")
    repo = case_dir / "work" / "repo"
    head = git("rev-parse", "HEAD", cwd=repo).stdout.strip()
    if head != expect_head:
        return f"{label}: expected HEAD {expect_head}, got {head}"
    if git("symbolic-ref", "-q", "HEAD", cwd=repo, check=False).returncode == 0:
        return f"{label}: HEAD is not detached"
    tree = fx["treeB"] if expect_head == fx["B"] else fx["treeA"]
    subj = fx["subjB"] if expect_head == fx["B"] else fx["subjA"]
    for needle in ("PROVENANCE_REQUESTED", target,
                   f"PROVENANCE_RESOLVED={expect_head}",
                   f"PROVENANCE_TREE={tree}",
                   f"PROVENANCE_SUBJECT={subj}"):
        if needle not in res.stdout:
            return f"{label}: missing expected output {needle!r}"
    return None


def main():
    failures = []
    checks = 0
    with tempfile.TemporaryDirectory(prefix="osc-wrapper-contract-") as td:
        base = Path(td)
        fx = build_fixture(base)
        for wrapper in WRAPPERS:
            if wrapper.name == "osc-adv-storage-checklist.yml":
                assert_rg_provisioning_before_project_commands(wrapper)
            block = make_block(wrapper, fx["remote"])
            for name, target, expect_ok, expect_head, dirty in cases(fx):
                checks += 1
                label = f"{wrapper.name}::{name}"
                case_dir = base / f"case-{wrapper.stem}-{name}"
                case_dir.mkdir()
                res = run_case(block, target, dirty, case_dir)
                problem = evaluate(fx, label, res, case_dir, target, expect_ok, expect_head)
                if problem:
                    failures.append(problem)
                else:
                    print(f"PASS {label}")
    print()
    for line in failures:
        print(f"ASSERT-FAIL {line}")
    if failures:
        print(f"CONTRACT RESULT: {checks - len(failures)} passed, {len(failures)} failed of {checks}")
        return 1
    print(f"CONTRACT RESULT: all {checks} assertions passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
