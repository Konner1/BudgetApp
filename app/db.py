import os

import psycopg
from psycopg.rows import dict_row


def connect():
    """One short-lived connection per request. Plenty for a prototype."""
    return psycopg.connect(os.environ["DATABASE_URL"], row_factory=dict_row)
