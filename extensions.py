# =============================================================================
# extensions.py — Shared Flask Extensions
# =============================================================================
# WHY this file exists:
#   Both app.py and models.py need access to the 'db' SQLAlchemy object.
#   If app.py creates db AND imports models.py, and models.py imports db
#   from app.py — that's a circular import.
#
#   The fix: db lives HERE in a neutral file. Neither app.py nor models.py
#   imports from each other. Both import from extensions.py instead.
#
# HOW SQLAlchemy two-phase init works:
#   Phase 1 → db = SQLAlchemy()       here in extensions.py (no app yet)
#   Phase 2 → db.init_app(app)        in app.py (binds db to the Flask app)
#
#   This is the official Flask-SQLAlchemy recommended pattern. The db object
#   is "dormant" until init_app() wires it to a real Flask app instance.
# =============================================================================

from flask_sqlalchemy import SQLAlchemy

# Create the db object WITHOUT passing 'app' — it's unbound for now.
# It will be connected to the Flask app via db.init_app(app) in app.py.
db = SQLAlchemy()
