"""Gunicorn settings, loaded from the working directory.

The logger class configures logging in the master, before its first line: the
app, and with it `create_app()`, is only loaded later in the worker.
"""

from gunicorn import glogging

from core.logging import configure_logging


class Logger(glogging.Logger):
    def setup(self, cfg) -> None:
        super().setup(cfg)
        configure_logging()


logger_class = Logger
accesslog = "-"
