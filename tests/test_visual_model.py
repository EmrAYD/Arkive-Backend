"""Görsel modelin yüklenme ayarı: işlemcide float32 (bfloat16 işlemcide çok yavaş)."""
import sys
import types

from app import visual_index


def _fakes(monkeypatch):
    torch = types.SimpleNamespace(float32="float32")
    loaded = {}

    class FakeST:
        def __init__(self, name, **kwargs):
            loaded.update(name=name, **kwargs)

    monkeypatch.setitem(sys.modules, "torch", torch)
    monkeypatch.setitem(sys.modules, "sentence_transformers", types.SimpleNamespace(SentenceTransformer=FakeST))
    return loaded


def test_model_loads_in_float32_on_cpu(monkeypatch):
    loaded = _fakes(monkeypatch)

    visual_index.GemmaEmbedder("google/embeddinggemma-2", "cpu", 8)._load()

    assert loaded["model_kwargs"] == {"dtype": "float32"}
    assert loaded["device"] == "cpu"
    assert loaded["config_kwargs"] == {"audio_config": None}


def test_model_keeps_its_own_type_on_gpu(monkeypatch):
    loaded = _fakes(monkeypatch)

    visual_index.GemmaEmbedder("google/embeddinggemma-2", "cuda", 8)._load()

    assert loaded["model_kwargs"] == {}
