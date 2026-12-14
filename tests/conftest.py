import pytest


class _NoSoil:
    def collect(self, geometry):
        return {"soil": {}, "provider": "test-stub"}


class _NoProductivity:
    def collect(self, geometry):
        return {"seasons": [], "productivity": None}


@pytest.fixture(autouse=True)
def offline_static_sources(monkeypatch):
    """Tests never reach SoilGrids or Sentinel archives; individual tests may override."""
    import app.automatic as automatic
    monkeypatch.setattr(automatic, "PublicSoil", _NoSoil)
    monkeypatch.setattr(automatic, "PublicProductivity", _NoProductivity)
