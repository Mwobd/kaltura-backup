import hashlib
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from kaltura_backup.cli import build_parser, main


def test_build_parser_accepts_config_argument() -> None:
    parser = build_parser()
    args = parser.parse_args(["--config", "custom.ini"])
    assert args.config == "custom.ini"


def test_build_parser_includes_help_text() -> None:
    parser = build_parser()
    help_text = parser.format_help()

    assert "Run the Kaltura backup workflow" in help_text
    assert "--config" in help_text


def test_build_parser_accepts_dry_run_argument() -> None:
    parser = build_parser()
    args = parser.parse_args(["--dry-run"])

    assert args.dry_run is True


def test_build_parser_accepts_log_ks_argument() -> None:
    args = build_parser().parse_args(["--dry-run", "--log-ks"])

    assert args.log_ks is True


def test_log_ks_requires_dry_run(tmp_path: Path, capsys) -> None:
    exit_code = main(["--config", str(tmp_path / "missing.ini"), "--log-ks"])
    captured = capsys.readouterr()

    assert exit_code == 2
    assert "only be used together with --dry-run" in captured.err


def test_build_parser_accepts_retry_failed_argument() -> None:
    parser = build_parser()
    args = parser.parse_args(["--retry-failed"])

    assert args.retry_failed is True


def test_build_parser_accepts_missing_md5_backfill_argument() -> None:
    args = build_parser().parse_args(["--backfill-missing-md5"])

    assert args.backfill_missing_md5 is True


def test_md5_backfill_cannot_be_combined_with_dry_run(capsys) -> None:
    exit_code = main(["--dry-run", "--backfill-missing-md5"])

    assert exit_code == 2
    assert "cannot be combined" in capsys.readouterr().err


def test_build_parser_supports_version_argument(capsys) -> None:
    parser = build_parser()

    try:
        parser.parse_args(["--version"])
    except SystemExit as exc:
        assert exc.code == 0
    else:
        raise AssertionError("Expected SystemExit for --version")

    captured = capsys.readouterr()
    assert "kaltura-backup" in captured.out


def test_main_returns_error_code_for_missing_config(tmp_path: Path, capsys) -> None:
    missing_config = tmp_path / "missing.ini"

    exit_code = main(["--config", str(missing_config)])
    captured = capsys.readouterr()

    assert exit_code == 2
    assert "Configuration error" in captured.err


class DummyClientManager:
    def connect(self) -> None:
        return None

    def disconnect(self) -> None:
        return None

    def list_entries(self, *args, **kwargs):
        return []

    def get_entry(self, entry_id: str):
        return {"id": entry_id, "name": "demo"}


def test_main_retries_failed_entries_from_state(tmp_path: Path, capsys) -> None:
    config_path = tmp_path / "config.ini"
    state_path = tmp_path / "backup_state.json"

    config_path.write_text(
        "[Connection]\nPartnerId = 123\nAdminSecret = secret\nServiceUrl = https://example.invalid\n"
        "[Paths]\nBackupDir = backups\nCsvDir = csv\nLogDir = logs\nReportDir = reports\nStateFile = " + str(state_path).replace('\\', '/') + "\n"
        "[Download]\nWorkers = 1\nRetryCount = 0\nRetryDelaySeconds = 1\nTimeout = 5\nSkipOlderThanHours = 1\nResumeDownloads = false\nVerifyChecksum = false\n"
        "[Export]\nSaveMetadata = true\nSaveApiResponses = false\nSaveCaptions = false\nSaveThumbnails = false\nSaveAttachments = false\n"
        "[metadata_profiles]\n"
        "[Logging]\nLevel = INFO\nKeepLogs = 1\n",
        encoding="utf-8",
    )

    state_path.write_text(
        '{"format_version": 1, "partner_id": 123, "created_at": 0, "updated_at": 0, "statistics": {}, "entries": {"entry-1": {"entry_id": "entry-1", "name": "demo", "updated_at": 1, "created_at": 1, "status": "FAILED", "downloads": {}, "retry": {}}}}',
        encoding="utf-8",
    )

    exit_code = main(
        ["--config", str(config_path), "--retry-failed"],
        client_manager_factory=lambda configuration, logger: DummyClientManager(),
    )

    captured = capsys.readouterr()

    assert exit_code == 0
    assert "Starting Kaltura backup" in captured.out
    assert state_path.exists()


def test_database_sync_connects_and_disconnects_client(tmp_path: Path, monkeypatch, capsys) -> None:
    config_path = tmp_path / "config.ini"
    config_path.write_text(
        "[Connection]\nPartnerId = 123\nAdminSecret = secret\nServiceUrl = https://example.invalid\n"
        "[Paths]\nBackupDir = backup\nCsvDir = csv\nLogDir = logs\nReportDir = reports\nStateFile = state.json\n"
        "[Download]\nWorkers = 1\nRetryCount = 0\nRetryDelaySeconds = 0\nTimeout = 5\nSkipOlderThanHours = 0\nResumeDownloads = false\nVerifyChecksum = false\n"
        "[Export]\nSaveMetadata = false\nSaveApiResponses = false\nSaveCaptions = false\nSaveThumbnails = false\nSaveAttachments = false\n"
        "[mysql]\nhost = localhost\ndatabase = backup\nuser = user\npassword = pass\n"
        "[Logging]\nLevel = INFO\nKeepLogs = 1\n",
        encoding="utf-8",
    )

    class Client:
        def __init__(self) -> None:
            self.connected = False
            self.events = []

        def connect(self) -> None:
            self.connected = True
            self.events.append("connect")

        def disconnect(self) -> None:
            self.connected = False
            self.events.append("disconnect")

    class Database:
        def __init__(self, configuration, logger) -> None:
            self.logger = logger

        def sync_if_due(self, client_manager, force=False):
            assert client_manager.connected
            return True

    client = Client()
    monkeypatch.setattr("kaltura_backup.cli.DatabaseManager", Database)

    exit_code = main(
        ["--config", str(config_path), "--db-sync"],
        client_manager_factory=lambda configuration, logger: client,
    )

    assert exit_code == 0
    assert client.events == ["connect", "disconnect"]
    assert "Database sync completed." in capsys.readouterr().out


def test_main_backfills_missing_video_md5_hashes(tmp_path: Path, monkeypatch, capsys) -> None:
    config_path = tmp_path / "config.ini"
    backup_dir = tmp_path / "backups"
    media_dir = backup_dir / "entry-1"
    media_dir.mkdir(parents=True)
    media_bytes = b"existing-video-content"
    (media_dir / "capture.webm").write_bytes(media_bytes)
    config_path.write_text(
        "[Connection]\nPartnerId = 123\nAdminSecret = secret\nServiceUrl = https://example.invalid\n"
        f"[Paths]\nBackupDir = {backup_dir.as_posix()}\nCsvDir = csv\nLogDir = logs\n"
        "ReportDir = reports\nStateFile = state.json\n"
        "[Download]\nWorkers = 1\nRetryCount = 0\nRetryDelaySeconds = 1\nTimeout = 5\n"
        "SkipOlderThanHours = 1\nResumeDownloads = false\nVerifyChecksum = false\n"
        "[Export]\nSaveMetadata = false\nSaveApiResponses = false\nSaveCaptions = false\n"
        "SaveThumbnails = false\nSaveAttachments = false\n"
        "[metadata_profiles]\n"
        "[Logging]\nLevel = INFO\nKeepLogs = 1\n"
        "[mysql]\nhost = localhost\ndatabase = backup\nuser = user\npassword = pass\n",
        encoding="utf-8",
    )
    updated = []

    class Database:
        def __init__(self, configuration, logger) -> None:
            pass

        def ensure_schema(self) -> None:
            pass

        def get_entries_missing_md5_hash(self) -> list[str]:
            return ["entry-1", "entry-without-file"]

        def update_entry_md5_hash(self, entry_id: str, md5_hash: str) -> None:
            updated.append((entry_id, md5_hash))

    class Logger:
        def set_level(self, _level) -> None:
            pass

        def info(self, *_args) -> None:
            pass

        def warning(self, *_args) -> None:
            pass

        def error(self, *_args) -> None:
            pass

        def exception(self, *_args) -> None:
            pass

    monkeypatch.setattr("kaltura_backup.cli.DatabaseManager", Database)
    monkeypatch.setattr("kaltura_backup.cli.initialize_logger", lambda _configuration: Logger())

    exit_code = main(
        ["--config", str(config_path), "--backfill-missing-md5"],
        client_manager_factory=lambda *_args: (_ for _ in ()).throw(
            AssertionError("Backfill must not connect to Kaltura")
        ),
    )

    assert exit_code == 0
    assert updated == [
        ("entry-1", hashlib.md5(media_bytes, usedforsecurity=False).hexdigest())
    ]
    assert "1 updated, 1 skipped" in capsys.readouterr().out
