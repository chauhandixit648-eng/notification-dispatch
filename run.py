"""Start the API. Run the worker separately: python -m app.worker"""
import os

from app.api import create_app

if __name__ == "__main__":
    # Development server. In production run behind a WSGI server such as gunicorn or waitress.
    create_app().run(host="127.0.0.1", port=int(os.environ.get("PORT", 8000)), threaded=True)
