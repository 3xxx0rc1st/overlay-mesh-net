"""Ожидаемые ошибки Core. Код (`code`) стабилен и предназначен для программной обработки."""

from __future__ import annotations

from typing import Any


class MeshError(Exception):
    """Ошибка, которую CLI превращает в JSON-ответ с ненулевым кодом возврата.

    Коды: invalid_input, invalid_config, secret_in_config, network_exists, network_not_found,
    host_exists, host_not_found, state_error, backend_unavailable, backend_error,
    deployment_in_progress, deployment_not_found, host_unreachable, operation_not_found.
    """

    def __init__(
        self,
        code: str,
        message: str,
        details: list[dict[str, Any]] | None = None,
        exit_code: int = 2,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or []
        self.exit_code = exit_code

    def to_dict(self) -> dict[str, Any]:
        error: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.details:
            error["details"] = self.details
        return error
