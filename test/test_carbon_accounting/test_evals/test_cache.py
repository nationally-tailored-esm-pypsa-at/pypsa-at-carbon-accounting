# SPDX-FileCopyrightText: 2023-2026 Austrian Gas Grid Management AG
#
# SPDX-License-Identifier: MIT
# For license information, see the LICENSE.txt file in the project root.
"""Unit tests for evals/carbon_accounting/cache.py."""

import os
import threading

import pandas as pd
import pypsa
import pytest

from evals.carbon_accounting import cache
from evals.stats import ESMStatistics


@pytest.fixture(autouse=True)
def empty_memory(monkeypatch):
    """Start every test with empty in-memory caches, like a fresh kernel."""
    monkeypatch.setattr(cache, "_results", {})
    monkeypatch.setattr(cache, "_networks", {})


class Counter:
    """Return a frame and count the calls."""

    def __init__(self):
        self.calls = 0

    def __call__(self):
        self.calls += 1
        return pd.DataFrame({"value": [self.calls]})


class TestKeys:
    def test_key_ignores_set_and_dict_order(self):
        a = cache.cache_key("f", {"x": {"b", "a"}, "y": 1}, version="v")
        b = cache.cache_key("f", {"y": 1, "x": {"a", "b"}}, version="v")
        assert a == b

    @pytest.mark.parametrize(
        "other", [("g", "AT"), ("f", "DE")], ids=["name", "argument"]
    )
    def test_key_changes(self, other):
        assert cache.cache_key("f", "AT", version="v") != cache.cache_key(
            *other, version="v"
        )

    def test_key_changes_with_code(self):
        assert cache.cache_key("f", version="v1") != cache.cache_key("f", version="v2")

    def test_file_state_changes_with_content(self, tmp_path):
        path = tmp_path / "solved_2030.nc"
        path.write_text("a")
        before = cache.file_state([path])
        path.write_text("ab")
        assert cache.file_state([path]) != before

    def test_code_version_changes_with_code(self, tmp_path):
        module = tmp_path / "module.py"
        module.write_text("x = 1")
        before = cache.code_version.__wrapped__(tmp_path)
        module.write_text("x = 2")
        assert cache.code_version.__wrapped__(tmp_path) != before

    def test_code_version_changes_with_dependencies(self, tmp_path, monkeypatch):
        (tmp_path / "module.py").write_text("x = 1")
        before = cache.code_version.__wrapped__(tmp_path)
        monkeypatch.setattr(cache.importlib.metadata, "version", lambda p: "0.0.0")
        assert cache.code_version.__wrapped__(tmp_path) != before

    def test_code_version_ignores_notebooks(self, tmp_path):
        (tmp_path / "notebooks").mkdir()
        (tmp_path / "module.py").write_text("x = 1")
        before = cache.code_version.__wrapped__(tmp_path)
        (tmp_path / "notebooks" / "notebook.py").write_text("y = 1")
        assert cache.code_version.__wrapped__(tmp_path) == before


class TestCached:
    def test_computes_once(self, tmp_path):
        compute = Counter()
        first = cache.cached("f", compute, "AT", directory=tmp_path)
        second = cache.cached("f", compute, "AT", directory=tmp_path)
        assert compute.calls == 1
        assert second.equals(first)

    def test_survives_restart(self, tmp_path, monkeypatch):
        compute = Counter()
        first = cache.cached("f", compute, "AT", directory=tmp_path)
        monkeypatch.setattr(cache, "_results", {})
        assert cache.is_cached("f", "AT", directory=tmp_path)
        assert cache.cached("f", compute, "AT", directory=tmp_path).equals(first)
        assert compute.calls == 1

    def test_other_key_computes_again(self, tmp_path):
        compute = Counter()
        cache.cached("f", compute, "AT", directory=tmp_path)
        cache.cached("f", compute, "DE", directory=tmp_path)
        assert compute.calls == 2
        assert not cache.is_cached("f", "FR", directory=tmp_path)

    def test_unreadable_entry_computes_again(self, tmp_path, monkeypatch):
        compute = Counter()
        cache.cached("f", compute, "AT", directory=tmp_path)
        monkeypatch.setattr(cache, "_results", {})
        for path in tmp_path.glob("*.pkl"):
            path.write_bytes(b"broken")
        cache.cached("f", compute, "AT", directory=tmp_path)
        assert compute.calls == 2

    def test_failed_write_returns_result(self, tmp_path):
        # a file in place of the cache directory makes every write fail
        (tmp_path / "file").write_text("not a directory")
        directory = tmp_path / "file" / "results"
        compute = Counter()
        result = cache.cached("f", compute, "AT", directory=directory)
        assert result["value"].tolist() == [1]
        assert cache.cached("f", compute, "AT", directory=directory) is result
        assert compute.calls == 1


class TestNetworks:
    @pytest.fixture(scope="class")
    @classmethod
    def files(cls, tmp_path_factory):
        root = tmp_path_factory.mktemp("results")
        files = {}
        for scenario in ("base", "carrier"):
            for horizon in ("2050", "2030"):
                n = pypsa.Network()
                n.add("Bus", f"{scenario}-{horizon}")
                path = root / scenario / f"solved_{horizon}.nc"
                path.parent.mkdir(exist_ok=True)
                n.export_to_netcdf(path)
                files.setdefault(scenario, {})[horizon] = path
        return files

    def test_reads_all_files(self, files):
        networks = cache.networks(files, workers=4)
        assert list(networks) == ["base", "carrier"]
        assert list(networks["base"]) == ["2030", "2050"]
        n = networks["carrier"]["2030"]
        assert list(n.buses.index) == ["carrier-2030"]
        assert isinstance(n.statistics, ESMStatistics)
        assert n.year == "2030"

    def test_reads_in_parallel(self, files, monkeypatch):
        # every read waits for the others: sequential reads break the barrier
        barrier = threading.Barrier(4, timeout=10)

        def read(path):
            barrier.wait()
            return pypsa.Network()

        monkeypatch.setattr(cache, "_read", read)
        cache.networks(files, workers=4)
        assert not barrier.broken

    def test_reads_once(self, files):
        first = cache.networks({"base": files["base"]})
        second = cache.networks(files)
        assert second["base"]["2030"] is first["base"]["2030"]

    def test_failed_read_raises(self, tmp_path):
        broken = tmp_path / "solved_2030.nc"
        broken.write_text("no netcdf")
        other = tmp_path / "solved_2050.nc"
        other.write_text("no netcdf either")
        with pytest.raises(RuntimeError, match="solved_20"):
            cache.networks({"s": {"2030": broken, "2050": other}})


def test_cache_dir_is_ignored_by_git():
    assert "__marimo__" in cache.CACHE_DIR.parts
    assert os.path.relpath(cache.CACHE_DIR, cache.EVALS).startswith("carbon_accounting")
