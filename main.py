#!/usr/bin/env python3
"""Desktop & CLI entry point for NCM Tag Extractor."""
from __future__ import annotations

import sys
from pathlib import Path


def main() -> int:
    # Dispatch to pure headless CLI BEFORE importing PySide6/Qt
    from cli import main as cli_main
    from cli import should_use_cli

    if should_use_cli(sys.argv[1:]):
        return cli_main(sys.argv[1:])

    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication

    from core.config import get_default_config_path
    from gui.main_window import MainWindow

    # Enable modern Linux desktop portal (native KDE Dolphin / GNOME Nautilus)
    if sys.platform.startswith("linux"):
        import os
        os.environ.setdefault("QT_USE_PORTAL", "1")

    # High DPI & rendering attributes
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )

    app = QApplication(sys.argv)
    app.setApplicationName("NCMTagExtractor")
    app.setApplicationDisplayName("NCM Tag Extractor")

    config_path = get_default_config_path()
    window = MainWindow(config_path=config_path)

    # If file or folder arguments are passed via command-line, add them
    if len(sys.argv) > 1:
        for arg in sys.argv[1:]:
            p = Path(arg).resolve()
            if p.exists():
                str_p = str(p)
                existing = [window.input_list.item(i).text() for i in range(window.input_list.count())]
                if str_p not in existing:
                    window.input_list.addItem(str_p)
        window._save_ui_to_config()

    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
