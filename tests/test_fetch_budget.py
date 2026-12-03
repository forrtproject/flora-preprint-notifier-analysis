"""Papers the library could not supply must not use up the allowance of later runs."""
from __future__ import annotations

import datetime as dt
import importlib.util
from pathlib import Path
from types import SimpleNamespace

spec = importlib.util.spec_from_file_location("followup", Path(__file__).parents[1] / "scripts" / "02_extract_followup.py")
followup = importlib.util.module_from_spec(spec)
import sys  # noqa: E402

sys.modules["followup"] = followup
spec.loader.exec_module(followup)


def test_each_paper_gets_one_library_attempt(tmp_path, monkeypatch):
    asked = []

    def plan(row, *a):
        return SimpleNamespace(vor_doi="10.1/" + row["osf_id"], vor_title="T", vor_journal="J", versions_by_id={},
                               probe=SimpleNamespace(followup_status="version_of_record", fallback_preprint_osf_id=""))

    def candidates(session, *, doi, browser, **kw):
        if browser:
            asked.append(doi)
        return iter(())

    monkeypatch.setattr(followup, "plan_document", plan)
    monkeypatch.setattr(followup, "load_confirmed_vors", lambda *a, **k: {})
    monkeypatch.setattr(followup.fulltext, "fetch_vor_candidates", candidates)
    for _ in range(3):
        followup.stage_fetch(eligible_rows=[{"osf_id": x} for x in "abc"], out_dir=tmp_path,
                             cutoff_utc=dt.datetime(2027, 3, 7, tzinfo=dt.timezone.utc), mailto="", osf_token="",
                             require_reviewed=False, browser=True, max_browser=2)
    assert asked == ["10.1/a", "10.1/b", "10.1/c"]
