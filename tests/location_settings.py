"""Isolated SQLite settings for location API integration tests; never touches business DB."""
import os

os.environ.setdefault('django_secret_key', 'location-tests-only')
os.environ.setdefault('wardrobe_db_password', 'unused')
os.environ.setdefault('wardrobe_localhost', 'http://127.0.0.1:8000')
os.environ.setdefault('wardrobe_backupdir', '/tmp')

from wardrobe.settings import *  # noqa: E402,F403

DATABASES = {
    'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'},
    'business': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'},
}
