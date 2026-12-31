def test_worktree_is_removed_after_exception(target_status):
    with pytest.raises(RuntimeError):
        with temporary_target_worktree(
            target="autonomy",
            base_sha=target_status["autonomy"]["base_sha"],
            task_id="cleanup-test",
        ) as workspace:
            path = workspace.path
            raise RuntimeError("boom")
    assert not path.exists()


def test_apply_edit_rejects_nonunique_text(workspace):
    with pytest.raises(WorkspaceToolError, match="exactly once"):
        apply_edit(workspace, "example.py", "duplicate", "replacement")


def test_path_escape_is_rejected(workspace):
    with pytest.raises(WorkspaceToolError):
        read_file(workspace, "../.env")


def test_generated_diff_applies_at_same_base(workspace):
    apply_edit(workspace, "example.py", "old value", "new value")
    patch = generate_validated_diff(workspace)
    assert patch.startswith("diff --git ")
