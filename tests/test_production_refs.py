"""The notifier's own reference code, run without its database or the network."""
from __future__ import annotations

import pytest

from flora_analysis import production_refs as pr

pytestmark = pytest.mark.skipif(not (pr.DEFAULT_NOTIFIER / "osf_sync").is_dir(), reason="needs the notifier checkout")


class Resp:
    def __init__(self, status=200, data=None):
        self.status_code, self._data, self.headers, self.url, self.text = status, data or {}, {}, "", ""
        self.content, self.encoding, self.ok = b"", "utf-8", status < 400

    def __bool__(self):
        return self.ok

    def json(self):
        return self._data

    def raise_for_status(self):
        pass


@pytest.fixture
def prod(tmp_path, monkeypatch):
    monkeypatch.setattr(pr.time, "sleep", lambda s: None)
    p = pr.ProductionReferences(cache_path=tmp_path / "c.sqlite")
    monkeypatch.setattr(p.crossref.time, "sleep", lambda s: None)
    return p


def test_dois_are_validated_without_a_database(prod, monkeypatch):
    asked = []
    monkeypatch.setattr(pr.requests, "get", lambda url, **k: asked.append(url) or Resp(200, {"responseCode": 1}))
    rows = prod.validate_dois([{"ref_id": "b1", "title": "T", "doi": "10.1037/wrong123",
                                "raw_citation": "Doe (2020). T. https://doi.org/10.1037/right123", "year": "2020"}])
    assert [(r["doi"], r["doi_source"], r["year"]) for r in rows] == [("10.1037/right123", "tei_raw", 2020)]
    assert "osf_id" not in rows[0]
    assert all("doi.org/api/handles" in u for u in asked)


def test_outages_are_counted_and_not_cached(prod, monkeypatch):
    ref = {"ref_id": "b1", "title": "The chameleon effect", "authors": ["T Chartrand"], "year": 1999,
           "raw_citation": "Chartrand (1999). The chameleon effect."}
    monkeypatch.setattr(pr.requests, "get", lambda url, **k: Resp(429))
    assert not prod.augment([ref])[0].get("doi") and prod.failed_lookups
    item = {"DOI": "10.1037/0022-3514.76.6.893", "title": ["The chameleon effect"], "score": 90,
            "issued": {"date-parts": [[1999]]}, "author": [{"given": "T", "family": "Chartrand"}], "container-title": []}
    monkeypatch.setattr(pr.requests, "get", lambda url, **k: Resp(200, {"message": {"items": [item]}, "results": []}))
    before = prod.failed_lookups
    assert prod.augment([ref])[0]["doi"] == "10.1037/0022-3514.76.6.893" and prod.failed_lookups == before


def test_openalex_is_asked_only_about_possible_targets(prod, monkeypatch):
    asked = []

    def get(url, params=None, **k):
        if "openalex" in url:
            asked.append(params["filter"])
        return Resp(200, {"message": {"items": []}, "results": []})

    monkeypatch.setattr(pr.requests, "get", get)
    refs = [{"ref_id": str(i), "title": t, "authors": [], "raw_citation": f"Doe (1999). {t}."} for i, t in
            enumerate(("The chameleon effect: the perception behavior link", "Working memory and attention in ageing"))]
    prod.augment(refs, target_titles=["The chameleon effect: The perception–behavior link and social interaction"])
    assert asked and all("chameleon" in a for a in asked)
