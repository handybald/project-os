from __future__ import annotations

import json

import pytest
import yaml

from projectos.core.task_manager import TaskManager
from projectos.exceptions import ValidationError
from projectos.services import knowledge_service as ks
from tests.conftest import Ctx, git


def seed(ctx: Ctx) -> None:
    files = {
        "LICENSE": "MIT\n",
        "docs/guide.md": "# Guide\nHow to use the app.\n",
        "CLAUDE_SESSION_2024.md": "# Session\nchat log\n",
        "IMPLEMENTATION_SUMMARY.md": "# Summary\nUses SQLite for storage.\n",
        "TODO.md": "# TODO\n- add export to CSV\n",
        "STORE_NOTES.md": "# Store\n",
        "copy_of_guide.md": "# Guide\nHow to use the app.\n",
        "LEAKY_NOTES.md": "# notes\napi_key = sk-abcdefghijklmnopqrstuvwxyz123456\n",
    }
    for rel, text in files.items():
        p = ctx.repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    (ctx.repo / "build.sh").write_text("cat STORE_NOTES.md\n")
    git(ctx.repo, "add", "-A")
    git(ctx.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "docs")
    (ctx.repo / "untracked_debug_notes.md").write_text("# debug\nfoo\n")


def classes(docs: list[ks.DocFile]) -> dict[str, str]:
    return {d.path: d.classification for d in docs}


def test_scan_deterministic_rules(ctx: Ctx) -> None:
    seed(ctx)
    c = classes(ks.scan(ctx.project))
    assert c["README.md"] == "protected"
    assert c["AGENTS.md"] == "protected"
    assert c["STORE_NOTES.md"] == "protected"  # referenced by build tooling
    assert c["CLAUDE_SESSION_2024.md"] == "archive"
    assert c["IMPLEMENTATION_SUMMARY.md"] == "extract_and_archive"
    assert c["TODO.md"] == "convert_to_task"
    assert c["LEAKY_NOTES.md"] == "manual_review"
    assert c["untracked_debug_notes.md"] == "extract_and_archive"
    assert c["copy_of_guide.md"] == "archive" or c["docs/guide.md"] == "archive"
    assert not any(p.startswith("management/") for p in c)


def test_agent_cannot_remove_protected_files(ctx: Ctx) -> None:
    seed(ctx)
    docs = ks.scan(ctx.project)
    notes = ks.merge_agent(
        docs,
        {
            "files": {
                "README.md": {"class": "archive"},
                "LEAKY_NOTES.md": {"class": "archive"},
                "docs/guide.md": {"class": "update", "reason": "x"},
            }
        },
    )
    c = classes(docs)
    assert c["README.md"] == "protected" and c["LEAKY_NOTES.md"] == "manual_review"
    assert c["docs/guide.md"] == "update" and len(notes) == 2


def test_consolidate_apply_and_restore(ctx: Ctx) -> None:
    seed(ctx)
    knowledge = {
        "files": {
            "IMPLEMENTATION_SUMMARY.md": {
                "class": "extract_and_archive",
                "reason": "has facts",
                "knowledge_ids": ["K1"],
            }
        },
        "knowledge": [
            {
                "id": "K1",
                "kind": "fact",
                "target": "Knowledge/Architecture.md",
                "text": "Storage uses SQLite.",
                "sources": ["IMPLEMENTATION_SUMMARY.md"],
                "verified": False,
            },
            {"id": "K2", "kind": "task", "text": "Add export to CSV", "sources": ["TODO.md"]},
            {
                "id": "K3",
                "kind": "decision",
                "text": "Use SQLite",
                "sources": ["IMPLEMENTATION_SUMMARY.md"],
            },
        ],
    }
    ctx.scenario(
        {
            "knowledge_classify": [
                {
                    "status": "success",
                    "summary": "classified",
                    "details": "```json\n" + json.dumps(knowledge) + "\n```",
                }
            ]
        }
    )
    (ctx.repo / "docs" / "guide.md").write_text("# Guide\nSee [todo](../TODO.md)\n")
    git(ctx.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qam", "link")
    p = ks.create_proposal(ctx.app, ctx.project)
    removing = {f["path"] for f in p["files"] if f["classification"] in ks.REMOVING}
    assert {"CLAUDE_SESSION_2024.md", "IMPLEMENTATION_SUMMARY.md", "TODO.md"} <= removing
    assert (ctx.repo / "TODO.md").exists()  # dry run removed nothing
    # user modifies one proposed file after the proposal → it must be skipped
    (ctx.repo / "TODO.md").write_text("# TODO\n- changed by user\n")
    done = ks.apply_proposal(ctx.app, ctx.project)
    r = done["result"]
    assert "CLAUDE_SESSION_2024.md" in r["removed"]
    assert any(s[0] == "TODO.md" for s in r["skipped"])
    assert (ctx.repo / "TODO.md").read_text() == "# TODO\n- changed by user\n"
    assert not (ctx.repo / "CLAUDE_SESSION_2024.md").exists()
    assert not (ctx.repo / "untracked_debug_notes.md").exists()
    archive = ks.archive_root(ctx.app, "demo")
    manifest = yaml.safe_load((archive / "manifest.yaml").read_text())["entries"]
    sess = next(e for e in manifest if e["original_path"] == "CLAUDE_SESSION_2024.md")
    assert sess["archive_path"].startswith("Archive/demo/AI-Sessions/")
    assert ks.sha256_file(ctx.app.workspace_root / sess["archive_path"]) == sess["sha256"]
    arch = (ctx.project.mgmt / "Knowledge" / "Architecture.md").read_text()
    assert "Storage uses SQLite." in arch and "unverified" in arch
    cands = (ctx.project.mgmt / "Decisions" / "Legacy-Decision-Candidates.md").read_text()
    assert "NOT accepted" in cands
    assert any(t.meta.title == "Add export to CSV" for t in TaskManager(ctx.project).all())
    assert "D " in git(ctx.repo, "status", "--short")  # tracked removal staged, not committed
    with pytest.raises(ValidationError):
        ks.apply_proposal(ctx.app, ctx.project, done["id"])
    # restore the whole batch
    restored = ks.restore(ctx.app, ctx.project, done["id"])
    assert "CLAUDE_SESSION_2024.md" in restored
    assert (ctx.repo / "CLAUDE_SESSION_2024.md").read_text() == "# Session\nchat log\n"


def test_archive_never_overwrites_and_refuses_secrets(ctx: Ctx) -> None:
    seed(ctx)
    e1 = ks.archive_paths(ctx.app, ctx.project, ["docs/guide.md"], "test")[0]
    (ctx.repo / "docs" / "guide.md").write_text("# Guide v2\n")
    e2 = ks.archive_paths(ctx.app, ctx.project, ["docs/guide.md"], "test")[0]
    assert e1["archive_path"] != e2["archive_path"]
    root = ctx.app.workspace_root
    assert (root / e1["archive_path"]).read_text() == "# Guide\nHow to use the app.\n"
    with pytest.raises(ValidationError, match="secrets"):
        ks.archive_paths(ctx.app, ctx.project, ["LEAKY_NOTES.md"], "test")
    with pytest.raises(Exception):  # noqa: B017 - path escape
        ks.archive_paths(ctx.app, ctx.project, ["../outside.md"], "test")


def test_scan_skips_symlinks_and_ignored(ctx: Ctx, tmp_path) -> None:  # type: ignore[no-untyped-def]
    (tmp_path / "secret.md").write_text("outside\n")
    (ctx.repo / "link.md").symlink_to(tmp_path / "secret.md")
    (ctx.repo / ".gitignore").write_text("ignored.md\nnode_modules/\n")
    (ctx.repo / "ignored.md").write_text("x\n")
    (ctx.repo / "node_modules").mkdir()
    (ctx.repo / "node_modules" / "README.md").write_text("x\n")
    paths = {d.path for d in ks.scan(ctx.project)}
    assert "link.md" not in paths and "ignored.md" not in paths
    assert not any(p.startswith("node_modules") for p in paths)


def test_build_files_and_agent_tooling_protected_logs_archived(ctx: Ctx) -> None:
    for rel in (
        "linux/CMakeLists.txt",
        ".agent/workflows/run.md",
        "build_log.txt",
        "logs/test_run.txt",
    ):
        p = ctx.repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x\n")
    c = classes(ks.scan(ctx.project))
    assert c["linux/CMakeLists.txt"] == "protected"
    assert c[".agent/workflows/run.md"] == "protected"
    assert c["build_log.txt"] == "archive" and c["logs/test_run.txt"] == "archive"
