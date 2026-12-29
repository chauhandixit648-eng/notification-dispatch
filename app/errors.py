class ApiError(Exception):
    def __init__(self, status, code, message, details=None):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message
        self.details = details or []


def invalid(field, issue):
    return ApiError(422, "validation_error", "Request validation failed", [{"field": field, "issue": issue}])
