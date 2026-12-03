import logging
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from kaltura_backup.config import (
    Configuration,
    ConnectionConfig,
    DownloadConfig,
    ExportConfig,
    LoggingConfig,
    MetadataConfig,
    PathConfig,
)
from kaltura_backup.logging_utils import BackupLogger


def test_log_filename_includes_compact_date_stamp(tmp_path: Path) -> None:
    configuration = Configuration(
        connection=ConnectionConfig(
            partner_id=123,
            admin_secret="secret",
            service_url="https://example.invalid",
        ),
        paths=PathConfig(
            backup_dir=tmp_path / "backup",
            csv_dir=tmp_path / "csv",
            log_dir=tmp_path / "logs",
            report_dir=tmp_path / "reports",
            state_file=tmp_path / "state.json",
        ),
        download=DownloadConfig(
            workers=1,
            retry_count=0,
            retry_delay_seconds=0,
            timeout=5,
            skip_older_than_hours=0,
            resume_downloads=False,
            verify_checksum=False,
        ),
        export=ExportConfig(
            save_metadata=False,
            save_api_responses=False,
            save_captions=False,
            save_thumbnails=False,
            save_attachments=False,
        ),
        metadata=MetadataConfig(profile_fields={}),
        logging=LoggingConfig(level="INFO", keep_logs=1),
    )
    backup_logger = BackupLogger(configuration)

    try:
        file_handler = next(
            handler for handler in backup_logger.logger.handlers if isinstance(handler, logging.FileHandler)
        )
        assert re.fullmatch(r"kaltura_backup_\d{8}\.log", Path(file_handler.baseFilename).name)
    finally:
        for handler in backup_logger.logger.handlers[:]:
            handler.close()
            backup_logger.logger.removeHandler(handler)
