"""The errors the API reports: a message, a status code and sometimes a code."""

from flask import Flask, jsonify

from core.registry import ConfirmationRequired, InvalidProvider
from core.secrets import SecretError

# The status of a refused registry change; any other reason is a bad request.
_PROVIDER_STATUS = {
    "not_found": 404,
    "locked": 409,
    "locked_field": 409,
    "id_taken": 409,
    "kind_taken": 409,
}


class ApiError(Exception):
    """An error that is sent to the client as {"error": message}.

    Attributes:
        message (str): The text the client sees.
        status (int): The HTTP status code.
    """

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


def register_error_handlers(app: Flask) -> None:
    @app.errorhandler(ApiError)
    def _api_error(error: ApiError):
        return jsonify({"error": error.message}), error.status

    @app.errorhandler(InvalidProvider)
    def _invalid_provider(error: InvalidProvider):
        status = _PROVIDER_STATUS.get(error.code, 400)
        return jsonify({"error": str(error), "code": error.code}), status

    @app.errorhandler(SecretError)
    def _secret_error(error: SecretError):
        # The message of a SecretError never contains secret material.
        return jsonify({"error": error.reason, "code": "secret_error"}), 500

    @app.errorhandler(ConfirmationRequired)
    def _confirmation_required(error: ConfirmationRequired):
        body = {
            "error": str(error),
            "code": "confirmation_required",
            "provider": error.provider_id,
            "what": error.what,
            "url": error.url,
        }
        return jsonify(body), 409
