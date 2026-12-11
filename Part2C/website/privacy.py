"""Keep request targets out of the local HTTP log and unexpected errors opaque."""
from flask import jsonify, request
from werkzeug.exceptions import HTTPException
from werkzeug.serving import WSGIRequestHandler


class PrivateRequestHandler(WSGIRequestHandler):
    def log_request(self, code="-", size="-"):
        self.log("info", "HTTP response %s", code)

    def log_error(self, format, *args):
        self.log("error", "HTTP protocol error")


def install_private_errors(app):
    @app.errorhandler(Exception)
    def unexpected_error(error):
        if isinstance(error, HTTPException):
            return error
        app.logger.error("Request failed at endpoint %s", request.endpoint or "unknown")
        message = "The request could not be completed."
        if request.path.startswith("/api/"):
            return jsonify(error=message), 500
        return message, 500

    @app.after_request
    def private_referrers(response):
        response.headers["Referrer-Policy"] = "no-referrer"
        return response
