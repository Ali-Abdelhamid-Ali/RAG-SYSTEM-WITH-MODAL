"""The shared library Qdrant contract (``scr/stores/library/qdrant.py``).

The dense-v1 store and its collections were removed in release track D1; what
remains is the one typed settings object (D3), the bounded client shape, the
collection tuning builders and the search sweep profiles every hybrid store
call uses.
"""
from __future__ import annotations

import pytest

import scr.stores.library.qdrant as qdrant_module
from scr.stores.library.qdrant import (
    SEARCH_PROFILE_LIVE,
    SEARCH_PROFILE_NEIGHBOR,
    SEARCH_PROFILE_RECALL,
    LibraryQdrantError,
    LibraryQdrantSettings,
    build_library_qdrant_client,
    require_known_collection,
)


_ENV_NAMES = (
    "RAVEN_LIBRARY_QDRANT_URL", "RAVEN_LIBRARY_QDRANT_API_KEY", "QDRANT_TIMEOUT_SECONDS",
    "RAVEN_LIBRARY_QDRANT_HNSW_M", "RAVEN_LIBRARY_QDRANT_HNSW_EF_CONSTRUCT",
    "RAVEN_LIBRARY_QDRANT_FULL_SCAN_THRESHOLD_KB", "RAVEN_LIBRARY_QDRANT_SEGMENTS",
    "RAVEN_LIBRARY_QDRANT_INDEXING_THRESHOLD_KB", "RAVEN_LIBRARY_QDRANT_SEARCH_HNSW_EF",
    "RAVEN_LIBRARY_QDRANT_RECALL_HNSW_EF", "RAVEN_LIBRARY_QDRANT_SCALAR_QUANTIZATION",
    "RAVEN_LIBRARY_QDRANT_SPARSE_ON_DISK",
)


def test_the_dense_v1_store_and_collections_are_gone() -> None:
    for name in ("LibraryQdrantStore", "UNIVERSITY_COLLECTION", "STUDENT_COLLECTION",
                 "LibraryDenseIndexReader", "LibrarySearchHit", "LibraryVectorPoint"):
        assert not hasattr(qdrant_module, name), name


def test_settings_defaults_are_the_measured_values() -> None:
    settings = LibraryQdrantSettings.from_environment({})
    assert settings == LibraryQdrantSettings()
    assert (settings.hnsw_m, settings.hnsw_ef_construct, settings.full_scan_threshold_kb) == (16, 100, 10_000)
    assert (settings.segments, settings.indexing_threshold_kb) == (2, 20_000)
    assert (settings.live_hnsw_ef, settings.recall_hnsw_ef, settings.timeout_seconds) == (128, 256, 10)
    assert settings.scalar_quantization is False and settings.sparse_on_disk is False
    assert settings.url == "" and settings.api_key is None


def test_settings_read_every_env_name_once_and_hide_the_key() -> None:
    environ = {
        "RAVEN_LIBRARY_QDRANT_URL": " http://qdrant:6333 ", "RAVEN_LIBRARY_QDRANT_API_KEY": "secret-key",
        "QDRANT_TIMEOUT_SECONDS": "7", "RAVEN_LIBRARY_QDRANT_HNSW_M": "24",
        "RAVEN_LIBRARY_QDRANT_HNSW_EF_CONSTRUCT": "160", "RAVEN_LIBRARY_QDRANT_FULL_SCAN_THRESHOLD_KB": "5000",
        "RAVEN_LIBRARY_QDRANT_SEGMENTS": "5", "RAVEN_LIBRARY_QDRANT_INDEXING_THRESHOLD_KB": "0",
        "RAVEN_LIBRARY_QDRANT_SEARCH_HNSW_EF": "64", "RAVEN_LIBRARY_QDRANT_RECALL_HNSW_EF": "512",
        "RAVEN_LIBRARY_QDRANT_SCALAR_QUANTIZATION": "true", "RAVEN_LIBRARY_QDRANT_SPARSE_ON_DISK": "true",
    }
    settings = LibraryQdrantSettings.from_environment(environ)
    assert settings.url == "http://qdrant:6333" and settings.api_key == "secret-key"
    assert "secret-key" not in repr(settings)
    assert (settings.timeout_seconds, settings.hnsw_m, settings.hnsw_ef_construct) == (7, 24, 160)
    assert (settings.full_scan_threshold_kb, settings.segments, settings.indexing_threshold_kb) == (5000, 5, 0)
    assert (settings.live_hnsw_ef, settings.recall_hnsw_ef) == (64, 512)
    assert settings.scalar_quantization is True and settings.sparse_on_disk is True
    assert set(environ) == set(_ENV_NAMES)


@pytest.mark.parametrize(("name", "value", "message"), [
    ("RAVEN_LIBRARY_QDRANT_HNSW_M", "3", "at least 4"),
    ("RAVEN_LIBRARY_QDRANT_SEGMENTS", "0", "at least 1"),
    ("RAVEN_LIBRARY_QDRANT_INDEXING_THRESHOLD_KB", "-1", "at least 0"),
    ("RAVEN_LIBRARY_QDRANT_SEARCH_HNSW_EF", "many", "must be an integer"),
    ("QDRANT_TIMEOUT_SECONDS", "0", "at least 1"),
    ("RAVEN_LIBRARY_QDRANT_SCALAR_QUANTIZATION", "yes", "must be true or false"),
])
def test_an_invalid_setting_is_refused_with_its_env_name(name: str, value: str, message: str) -> None:
    with pytest.raises(RuntimeError, match=message) as error:
        LibraryQdrantSettings.from_environment({name: value})
    assert name in str(error.value)


def test_a_directly_built_settings_object_is_validated_too() -> None:
    with pytest.raises(ValueError, match="RAVEN_LIBRARY_QDRANT_HNSW_M"):
        LibraryQdrantSettings(hnsw_m=2)
    with pytest.raises(ValueError, match="RAVEN_LIBRARY_QDRANT_SPARSE_ON_DISK"):
        LibraryQdrantSettings(sparse_on_disk="true")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        LibraryQdrantSettings(segments=True)  # type: ignore[arg-type]


def test_collection_shape_is_built_from_the_settings() -> None:
    settings = LibraryQdrantSettings(hnsw_m=24, hnsw_ef_construct=160, segments=5)
    dense = settings.dense_vector_params()
    assert dense.size == qdrant_module.VECTOR_SIZE and dense.hnsw_config.m == 24
    assert dense.hnsw_config.ef_construct == 160 and dense.hnsw_config.full_scan_threshold == 10_000
    assert dense.quantization_config is None
    assert settings.optimizers_config().default_segment_number == 5
    assert settings.optimizers_config().indexing_threshold == 20_000
    assert settings.sparse_vector_params().index.on_disk is False
    assert LibraryQdrantSettings(sparse_on_disk=True).sparse_vector_params().index.on_disk is True


def test_scalar_quantization_is_opt_in_and_rescored() -> None:
    off = LibraryQdrantSettings()
    assert off.quantization_config() is None and off.search_params(SEARCH_PROFILE_LIVE).quantization is None
    on = LibraryQdrantSettings(scalar_quantization=True)
    quantization = on.dense_vector_params().quantization_config
    assert quantization.scalar.type == qdrant_module.ScalarType.INT8 and quantization.scalar.always_ram is True
    rescoring = on.search_params(SEARCH_PROFILE_LIVE).quantization
    assert rescoring is not None and rescoring.rescore is True and rescoring.ignore is False


def test_each_search_path_has_its_own_sweep_and_the_neighbor_path_is_exact() -> None:
    settings = LibraryQdrantSettings()
    live, recall = settings.search_params(SEARCH_PROFILE_LIVE), settings.search_params(SEARCH_PROFILE_RECALL)
    assert (live.hnsw_ef, live.exact) == (128, False)
    assert (recall.hnsw_ef, recall.exact) == (256, False)
    neighbor = settings.search_params(SEARCH_PROFILE_NEIGHBOR)
    assert neighbor.exact is True and neighbor.hnsw_ef == settings.live_hnsw_ef
    with pytest.raises(LibraryQdrantError, match="search profile is unknown"):
        settings.search_params("fastest-possible")


def test_the_client_builder_binds_the_settings_deadline_and_needs_a_url(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    class _Client:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(qdrant_module, "QdrantClient", _Client)
    settings = LibraryQdrantSettings(url="http://qdrant.invalid:6333", api_key="k", timeout_seconds=7)
    build_library_qdrant_client(settings=settings)
    limits = captured.pop("limits")
    assert captured == {"url": "http://qdrant.invalid:6333", "api_key": "k", "timeout": 7}
    assert limits.keepalive_expiry == settings.keepalive_expiry_seconds
    build_library_qdrant_client(settings=settings, url="http://other:6333", api_key="")
    assert captured["url"] == "http://other:6333" and captured["api_key"] == ""
    with pytest.raises(LibraryQdrantError, match="RAVEN_LIBRARY_QDRANT_URL is required"):
        build_library_qdrant_client(settings=LibraryQdrantSettings())


def test_require_known_collection_is_a_pure_name_check() -> None:
    require_known_collection("a", known={"a": object()}, message="unknown")
    with pytest.raises(LibraryQdrantError, match="unknown"):
        require_known_collection("university_materials", known={"a": object()}, message="unknown")


def test_the_client_keeps_idle_connections_below_the_server_window() -> None:
    """Qdrant closes idle connections at 5 s; equal client windows raced (2026-11-29)."""

    from scr.stores.library.qdrant import LibraryQdrantSettings, build_library_qdrant_client

    settings = LibraryQdrantSettings.from_environment({"RAVEN_LIBRARY_QDRANT_URL": "http://qdrant:6333"})
    assert settings.keepalive_expiry_seconds == 2.0
    limits = build_library_qdrant_client(settings=settings)._client._rest_args["limits"]
    assert (limits.max_connections, limits.max_keepalive_connections, limits.keepalive_expiry) == (100, 20, 2.0)
    assert LibraryQdrantSettings.from_environment(
        {"RAVEN_LIBRARY_QDRANT_KEEPALIVE_EXPIRY_SECONDS": "1.5"}
    ).keepalive_expiry_seconds == 1.5
    for bad in ("0", "-1", "61", "nan", "soon"):
        with pytest.raises(ValueError):
            LibraryQdrantSettings.from_environment({"RAVEN_LIBRARY_QDRANT_KEEPALIVE_EXPIRY_SECONDS": bad})
