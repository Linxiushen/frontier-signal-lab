"""Optional conservative admission policy for the frozen local Relay experiment."""
from contextlib import contextmanager
import logging
import sqlite3
from threading import local


FULL = "outstanding provider attempt limit reached"
RESERVE = f"""
    SELECT CASE WHEN (SELECT count(*) FROM outstanding_attempts) >= 4
                THEN RAISE(ABORT, '{FULL}') END;
    INSERT INTO outstanding_attempts(turn_id, attempt) VALUES (NEW.id, NEW.attempt);
"""
SCHEMA = f"""
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS outstanding_attempts (
    turn_id INTEGER NOT NULL,
    attempt INTEGER NOT NULL,
    PRIMARY KEY(turn_id, attempt)
);
CREATE TRIGGER IF NOT EXISTS reserve_new_attempt AFTER INSERT ON turns
WHEN NEW.model <> 'demo' BEGIN {RESERVE} END;
CREATE TRIGGER IF NOT EXISTS reserve_retry_attempt AFTER UPDATE OF attempt ON turns
WHEN NEW.model <> 'demo' AND NEW.attempt > OLD.attempt BEGIN {RESERVE} END;
COMMIT;
"""


def guarded_type(relay):
    """Construct the opt-in Relay class for a fresh, dedicated experiment database."""
    class GuardedRelay(relay.Relay):
        def __init__(self, database):
            current = local()
            self.attempt_context = current
            adapter = relay.providers.call

            def observe_reply(model, messages, attempt, **options):
                reply = adapter(model, messages, attempt, **options)
                if model != "demo":
                    try:
                        with self.transaction(write=True) as db:
                            db.execute("DELETE FROM outstanding_attempts WHERE turn_id=? AND attempt=?",
                                       (current.turn_id, attempt))
                    except sqlite3.Error:
                        logging.exception("Retaining outstanding reservation after accounting failure")
                return reply

            super().__init__(database, observe_reply)
            with self.transaction(write=True) as db:
                if not db.execute("SELECT 1 FROM sqlite_master WHERE name='outstanding_attempts'").fetchone():
                    if db.execute("SELECT 1 FROM turns LIMIT 1").fetchone():
                        raise ValueError("This experiment requires a fresh database")
                db.executescript(SCHEMA)

        @contextmanager
        def transaction(self, **options):
            try:
                with super().transaction(**options) as db:
                    yield db
            except sqlite3.IntegrityError as exc:
                if exc.sqlite_errorcode != sqlite3.SQLITE_CONSTRAINT_TRIGGER or str(exc) != FULL:
                    raise
                raise relay.InputError(503, FULL) from exc

        def run_turn(self, turn):
            self.attempt_context.turn_id = turn["id"]
            try:
                super().run_turn(turn)
            finally:
                del self.attempt_context.turn_id
    return GuardedRelay
