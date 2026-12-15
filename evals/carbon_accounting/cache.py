# SPDX-FileCopyrightText: 2023-2026 Austrian Gas Grid Management AG
#
# SPDX-License-Identifier: MIT
# For license information, see the LICENSE.txt file in the project root.
"""
Caches of the carbon accounting notebooks.

Two layers, both for solved runs whose files no longer change:

- :func:`networks` reads network files in parallel subprocesses and keeps them in
  memory for the lifetime of the kernel. Reading one high-resolution network from
  netCDF takes about 30 s, sending it back from a subprocess about 3 s.
- :func:`cached` stores the results of evaluation functions on disk, so they
  survive a kernel restart. A result is reused as long as its key, the state of
  the network files it was computed from and the evaluation code are unchanged.

Without a cache miss, no network is loaded at all.
"""

import contextlib
import hashlib
import importlib.metadata
import json
import logging
import os
import pickle
import subprocess
import sys
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from functools import cache
from pathlib import Path
from typing import Any, TypeVar

import pypsa

from evals.stats import ESMStatistics

logger = logging.getLogger(__name__)

T = TypeVar("T")

EVALS = Path(__file__).resolve().parents[1]
CACHE_DIR = Path(__file__).resolve().parent / "notebooks" / "__marimo__" / "results"
# parallel network reads; each worker needs memory for one network, so set
# CA_CACHE_WORKERS on machines with less memory
WORKERS = int(os.environ.get("CA_CACHE_WORKERS", 8))
# installed packages that change evaluation results, part of the code version
DEPENDENCIES = ("pypsa", "pandas", "numpy", "xarray", "netCDF4")

_networks: dict[tuple, pypsa.Network] = {}
_results: dict[str, Any] = {}


def file_state(files: Iterable[str | Path]) -> tuple:
    """Return path, size and modification time of files, the cache key of a run."""
    return tuple(
        (str(Path(f).resolve()), Path(f).stat().st_size, Path(f).stat().st_mtime_ns)
        for f in files
    )


@cache
def code_version(root: Path = EVALS) -> str:
    """
    Return a hash of the evaluation code, so that changed code invalidates results.

    Covers every Python and TOML file of the evals package except the notebooks,
    which only plot, and the installed versions of :data:`DEPENDENCIES`. Computed
    once per kernel: a kernel restart loads changed code and changes the hash.
    """
    digest = hashlib.sha256()
    for package in DEPENDENCIES:
        digest.update(f"{package}=={importlib.metadata.version(package)};".encode())
    for path in sorted([*root.rglob("*.py"), *root.rglob("*.toml")]):
        if "notebooks" in path.parts or "__pycache__" in path.parts:
            continue
        digest.update(str(path.relative_to(root)).encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


def _canonical(value: Any) -> Any:
    """Return a JSON-serialisable form of a key part that is stable across sessions."""
    if isinstance(value, Mapping):
        return {str(k): _canonical(v) for k, v in sorted(value.items(), key=str)}
    if isinstance(value, set | frozenset):
        return sorted((_canonical(v) for v in value), key=str)
    if isinstance(value, list | tuple):
        return [_canonical(v) for v in value]
    if isinstance(value, Path):
        return str(value)
    if value is None or isinstance(value, str | int | float | bool):
        return value
    return repr(value)


def cache_key(name: str, *parts: Any, version: str | None = None) -> str:
    """Return the cache key of a result: function name, key parts and code version."""
    payload = json.dumps(
        [name, _canonical(parts), version or code_version()], sort_keys=True
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def is_cached(name: str, *parts: Any, directory: Path = CACHE_DIR) -> bool:
    """Return whether :func:`cached` has a result for this key."""
    key = cache_key(name, *parts)
    return key in _results or (directory / f"{key}.pkl").exists()


def cached(
    name: str, compute: Callable[[], T], *parts: Any, directory: Path = CACHE_DIR
) -> T:
    """
    Return a stored result, or compute and store it.

    Parameters
    ----------
    name
        Name of the computation, e.g. the evaluation function.
    compute
        Computes the result; called only on a cache miss.
    *parts
        Everything else the result depends on: scenarios, country, arguments and
        :func:`file_state` of the network files.
    directory
        Where results are stored, one pickle per key.

    Returns
    -------
    :
        The result.
    """
    key = cache_key(name, *parts)
    if key in _results:
        return _results[key]
    path = directory / f"{key}.pkl"
    if path.exists():
        try:
            _results[key] = pickle.loads(path.read_bytes())
            return _results[key]
        except Exception as error:  # noqa: BLE001 - a broken entry is computed again
            logger.warning(f"Ignoring unreadable cache entry {path}: {error}")
    result = compute()
    _results[key] = result
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    try:
        directory.mkdir(parents=True, exist_ok=True)
        tmp.write_bytes(pickle.dumps(result, protocol=pickle.HIGHEST_PROTOCOL))
        tmp.replace(path)  # atomic, so another kernel never reads half a file
    except OSError as error:  # e.g. a full disk: the result is still returned
        logger.warning(f"Could not store cache entry {path}: {error}")
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
    return result


# a fresh interpreter per file: multiprocessing would re-import ``__main__``, the
# marimo kernel, in every worker
_READER = (
    "import pickle, sys, pypsa; "
    "sys.stdout.buffer.write(pickle.dumps(pypsa.Network(sys.argv[1]), protocol=5))"
)


def _read(path: str) -> pypsa.Network:
    """Read one network file in a subprocess and return it."""
    done = subprocess.run(
        [sys.executable, "-I", "-c", _READER, path], capture_output=True, check=False
    )
    if done.returncode:
        stderr = done.stderr.decode(errors="replace")[-2000:]
        raise RuntimeError(f"Reading {path} failed:\n{stderr}")
    return pickle.loads(done.stdout)


def networks(
    files: Mapping[str, Mapping[str, str | Path]], workers: int = WORKERS
) -> dict[str, dict[str, pypsa.Network]]:
    """
    Return the networks of scenarios, reading files not in memory in parallel.

    Parameters
    ----------
    files
        Network file per horizon per scenario, see ``find_scenarios``.
    workers
        Maximum number of files read at the same time.

    Returns
    -------
    :
        Network per horizon per scenario, horizons sorted. Like
        ``evals.fileio.read_networks``, with the ESM statistics accessor.
    """
    keys = {
        (scenario, horizon): file_state([path])[0]
        for scenario, horizons in files.items()
        for horizon, path in horizons.items()
    }
    missing = [
        state for state in dict.fromkeys(keys.values()) if state not in _networks
    ]
    if len(missing) == 1:
        _networks[missing[0]] = pypsa.Network(missing[0][0])
    elif missing:
        # threads only wait for the subprocesses, which do the reading
        with ThreadPoolExecutor(min(workers, len(missing))) as pool:
            for state, n in zip(missing, pool.map(_read, [s[0] for s in missing])):
                _networks[state] = n
    result: dict[str, dict[str, pypsa.Network]] = {}
    for scenario, horizons in files.items():
        result[scenario] = {}
        for horizon in sorted(horizons):
            n = _networks[keys[scenario, horizon]]
            if not isinstance(getattr(n, "statistics", None), ESMStatistics):
                n.statistics = ESMStatistics(n)
            n.year = horizon
            result[scenario][horizon] = n
    return result
