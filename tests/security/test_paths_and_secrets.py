from __future__ import annotations

from pathlib import Path

import pytest

from projectos.exceptions import PathSecurityError
from projectos.security import Redactor, safe_join


def test_safe_join_rejects_traversal_and_absolute(tmp_path: Path) -> None:
    for bad in ("../x", "a/../../x", "/etc/passwd"):
        with pytest.raises(PathSecurityError):
            safe_join(tmp_path, bad)
    assert safe_join(tmp_path, "a/b.md") == (tmp_path / "a/b.md").resolve()


def test_safe_join_rejects_symlink_escape(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (tmp_path / "outside").mkdir()
    (root / "link").symlink_to(tmp_path / "outside")
    with pytest.raises(PathSecurityError):
        safe_join(root, "link/secret.txt")


def test_redaction_of_registered_values_and_patterns() -> None:
    r = Redactor()
    r.register("supersecretvalue")
    text = (
        "token supersecretvalue and 123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsawq "
        "ghp_abcdefghijklmnopqrstuvwxyz0123456789 Authorization: Bearer abc.def"
    )
    out = r(text)
    assert "supersecretvalue" not in out
    assert "AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsawq" not in out
    assert "ghp_" not in out and "abc.def" not in out
    assert out.count("[REDACTED]") >= 4


def test_daemon_files_permissions(env: object) -> None:
    from projectos.daemon import ipc
    from projectos.paths import RuntimePaths

    paths = RuntimePaths.default()
    ipc.ensure_token(paths)
    assert paths.daemon_token.stat().st_mode & 0o777 == 0o600
    assert paths.state_dir.stat().st_mode & 0o777 == 0o700


def test_cli_errors_are_redacted() -> None:
    from typer.testing import CliRunner

    from projectos.cli import STATE, app, fail
    from projectos.security import redact

    redact.register("AAELqSECRETSECRETSECRET123")
    STATE.clear()

    @app.command("boom-test", hidden=True)
    def boom() -> None:
        fail("rejected token AAELqSECRETSECRETSECRET123")

    res = CliRunner().invoke(app, ["boom-test"])
    assert "AAELqSECRET" not in res.output and "[REDACTED]" in res.output


def test_logging_filter_redacts_bot_urls(caplog: pytest.LogCaptureFixture) -> None:
    import logging

    from projectos.security import RedactingFilter

    logger = logging.getLogger("t-redact")
    caplog.handler.addFilter(RedactingFilter())
    logger.warning("POST https://api.telegram.org/bot123456789:AAEsecretSECRETsecret_x/getMe")
    assert "AAEsecret" not in caplog.text and "/bot[REDACTED]" in caplog.text
