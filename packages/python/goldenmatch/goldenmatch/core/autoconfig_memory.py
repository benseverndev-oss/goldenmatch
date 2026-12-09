"""Cross-dataset memory for the auto-config controller.

SQLite-backed store of past committed configs keyed by data-shape signature.
``_initial_config`` consults the memory to short-circuit the v0 heuristic
when a previous run with the same shape converged successfully.

Tier 4 of the zero-config controller spec.

A stored config is only replayed by the same goldenmatch version under the same
``GOLDENMATCH_*`` settings (``runtime_key``). Without that, an upgrade's new
defaults or fixes never reached a returning user, and an env kill-switch was
ignored because the remembered config predated it (#3025).
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from goldenmatch.config.schemas import GoldenMatchConfig

logger = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS autoconfig_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    profile_signature TEXT NOT NULL,
    committed_config_json TEXT NOT NULL,
    succeeded INTEGER NOT NULL,
    n_iterations INTEGER NOT NULL,
    f1_proxy REAL,
    created_at TEXT NOT NULL,
    runtime_key TEXT
);
CREATE INDEX IF NOT EXISTS idx_autoconfig_sig ON autoconfig_runs (profile_signature, created_at DESC);
"""


# Rows kept per signature. Each row holds a full committed config (tf_freqs
# tables included, ~350 KB on a real file), and only the newest is ever read.
_MAX_ROWS_PER_SIGNATURE = 5

# Settings that never change what auto-config commits. Credentials and
# connection strings are also kept out so they are not hashed into a local file.
_RUNTIME_KEY_EXCLUDED = re.compile(r"TOKEN|KEY|SECRET|PASSWORD|DSN|URL|_DIR$|_PATH$|DEBUG")
_RUNTIME_KEY_IGNORED = frozenset({"GOLDENMATCH_AUTOCONFIG_MEMORY"})


def _goldenmatch_version() -> str:
    try:
        from importlib.metadata import version

        return version("goldenmatch")
    except Exception:  # not installed as a distribution (vendored / source tree)
        try:
            import goldenmatch

            return str(getattr(goldenmatch, "__version__", "unknown"))
        except Exception:
            return "unknown"


def runtime_key(environ: Any = None) -> str:
    """Fingerprint of what, besides the data, decides the committed config.

    The goldenmatch version plus every ``GOLDENMATCH_*`` setting, minus
    credentials, paths and the memory switch itself. A setting that turns out
    not to matter only costs a cache miss, which is the safe direction.
    """
    env = os.environ if environ is None else environ
    settings = sorted(
        (k, v)
        for k, v in env.items()
        if k.startswith("GOLDENMATCH_")
        and k not in _RUNTIME_KEY_IGNORED
        and not _RUNTIME_KEY_EXCLUDED.search(k)
    )
    key = (_goldenmatch_version(), tuple(settings))
    return hashlib.sha256(repr(key).encode()).hexdigest()[:16]


def profile_signature(df: Any, *, mode: str = "dedupe") -> str:
    """Compute a per-column-name signature for a DataFrame.

    Two frames hash to the same signature only when they have the same
    user-facing **column names** AND the same per-column dtypes. Just
    ``(n_cols, dtype_distribution)`` is too coarse — cached configs
    reference specific column names, and replaying a config that names
    columns the new frame doesn't have would crash the pipeline.

    Args:
        df: Input DataFrame (target frame in match mode).
        mode: "dedupe" or "match" — dedupe vs match runs are distinct keys even
              with the same shape.

    Returns:
        16-character hex string (truncated SHA-256).
    """
    # Sort by name so column ORDER doesn't change the signature; it's the
    # set of (name, dtype) pairs that matters.
    # Dual-rep (Frame lane): df may be a pl.DataFrame or a pa.Table. Read the
    # schema via the Arrow seam on the arrow lane so the path stays polars-free
    # (D6), and keep the polars branch byte-identical (the cache key is
    # dtype-string-sensitive, so the two lanes hash to distinct keys -- a benign
    # cache miss for a local cross-run cache, never a correctness issue).
    import pyarrow as _pa

    if isinstance(df, _pa.Table):
        pairs = sorted(
            (f.name, str(f.type))
            for f in df.schema
            if not f.name.startswith("__")
        )
    else:
        pairs = sorted(
            (c, str(df.schema[c]))
            for c in df.columns
            if not c.startswith("__")
        )
    key = (mode, tuple(pairs))
    return hashlib.sha256(repr(key).encode()).hexdigest()[:16]


class AutoConfigMemory:
    """SQLite-backed memory of past auto-config runs keyed by data-shape signature.

    Default path: ``~/.goldenmatch/autoconfig_memory.db``
    Tests: pass ``db_path=":memory:"`` for isolated in-memory databases.

    Thread safety: the underlying ``sqlite3.Connection`` is opened with
    ``check_same_thread=False`` and all access is serialized via an internal
    lock. Safe to share an instance across threads (e.g. when the default
    module-level memory is used by FastAPI worker threads). Heavy
    contention isn't expected — ``remember`` / ``lookup_best`` are
    millisecond-scale operations.
    """

    def __init__(self, db_path: str | Path | None = None) -> None:
        if db_path is None:
            default_dir = Path.home() / ".goldenmatch"
            default_dir.mkdir(parents=True, exist_ok=True)
            db_path = default_dir / "autoconfig_memory.db"

        self._db_path = str(db_path)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self._db_path, check_same_thread=False)
        with self._lock:
            self._conn.executescript(_SCHEMA)
            # Stores written before #3025 have no runtime_key column. Their rows
            # stay NULL and never match, so an upgrade starts them over.
            cols = {r[1] for r in self._conn.execute("PRAGMA table_info(autoconfig_runs)")}
            if "runtime_key" not in cols:
                self._conn.execute("ALTER TABLE autoconfig_runs ADD COLUMN runtime_key TEXT")
            self._conn.commit()

    # ------------------------------------------------------------------ write

    def remember(
        self,
        signature: str,
        config: GoldenMatchConfig,
        *,
        succeeded: bool,
        n_iterations: int,
        f1_proxy: float | None = None,
        runtime: str | None = None,
    ) -> None:
        """Persist one completed controller run.

        Args:
            signature: Profile signature from ``profile_signature()``.
            config: The committed ``GoldenMatchConfig`` to store.
            succeeded: True when final health != RED.
            n_iterations: Number of controller iterations completed.
            f1_proxy: Optional proxy metric (mass_above_threshold * (1 - mass_in_borderline)).
            runtime: ``runtime_key()`` to store under; defaults to the current one.
        """
        runtime = runtime_key() if runtime is None else runtime
        config_json = config.model_dump_json()
        created_at = datetime.now(UTC).isoformat()
        try:
            with self._lock:
                self._conn.execute(
                    """
                    INSERT INTO autoconfig_runs
                        (profile_signature, committed_config_json, succeeded,
                         n_iterations, f1_proxy, created_at, runtime_key)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (signature, config_json, int(succeeded), n_iterations, f1_proxy,
                     created_at, runtime),
                )
                self._conn.execute(
                    """
                    DELETE FROM autoconfig_runs
                    WHERE profile_signature = ? AND id NOT IN (
                        SELECT id FROM autoconfig_runs WHERE profile_signature = ?
                        ORDER BY created_at DESC, id DESC LIMIT ?
                    )
                    """,
                    (signature, signature, _MAX_ROWS_PER_SIGNATURE),
                )
                self._conn.commit()
        except sqlite3.Error as exc:
            logger.warning("autoconfig_memory: failed to persist run: %s", exc)

    # ------------------------------------------------------------------ read

    def lookup_best(
        self, signature: str, *, runtime: str | None = None,
    ) -> GoldenMatchConfig | None:
        """Return the most recent succeeded run's config for this signature.

        Only runs stored under the same ``runtime_key()`` count. Returns None
        if there is none.
        """
        hit = self.lookup_best_with_date(signature, runtime=runtime)
        return None if hit is None else hit[0]

    def lookup_best_with_date(
        self, signature: str, *, runtime: str | None = None,
    ) -> tuple[GoldenMatchConfig, str] | None:
        """``lookup_best`` plus the stored run's ``created_at`` (ISO, UTC)."""
        from goldenmatch.config.schemas import GoldenMatchConfig

        runtime = runtime_key() if runtime is None else runtime
        with self._lock:
            row = self._conn.execute(
                """
                SELECT committed_config_json, created_at
                FROM autoconfig_runs
                WHERE profile_signature = ? AND succeeded = 1 AND runtime_key = ?
                ORDER BY created_at DESC, id DESC
                LIMIT 1
                """,
                (signature, runtime),
            ).fetchone()
        if row is None:
            return None
        try:
            return GoldenMatchConfig.model_validate_json(row[0]), row[1]
        except Exception as exc:
            logger.warning(
                "autoconfig_memory: failed to deserialize cached config for %s: %s",
                signature, exc,
            )
            return None

    def all_for(self, signature: str) -> list[dict]:
        """All runs for a signature, sorted by created_at desc. For diagnostics."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT profile_signature, succeeded, n_iterations, f1_proxy, created_at
                FROM autoconfig_runs
                WHERE profile_signature = ?
                ORDER BY created_at DESC
                """,
                (signature,),
            ).fetchall()
        return [
            {
                "profile_signature": r[0],
                "succeeded": bool(r[1]),
                "n_iterations": r[2],
                "f1_proxy": r[3],
                "created_at": r[4],
            }
            for r in rows
        ]

    # ------------------------------------------------------------------ admin

    def clear(self) -> None:
        """Remove all rows. Primarily for tests."""
        with self._lock:
            self._conn.execute("DELETE FROM autoconfig_runs")
            self._conn.commit()

    def close(self) -> None:
        """Close the underlying database connection."""
        try:
            with self._lock:
                self._conn.close()
        except sqlite3.Error:
            pass
