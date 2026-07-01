import os
import sys

# Put the repo root on sys.path so tests can `import backend.sentry_backend`
# without installing the package. (The action modules import gi/GTK and are not
# importable in CI, so tests only touch the pure backend module.)
sys.path.insert(0, os.path.dirname(__file__))
