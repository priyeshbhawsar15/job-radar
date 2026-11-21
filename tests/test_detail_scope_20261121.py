"""Regressions for the 2026-11-21 production detail-extraction failures.

Fixtures in detail_scope_20261121/ are exact public provider responses recorded on
2026-11-21 for jobs that failed in production run 09fe3ee4 (plus rejection controls).
They replay offline; no test here performs real HTTP.
"""

import json
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from job_radar.adapters.base import ExtractedCandidate
from job_radar.db.models.board import Board, BoardRevision
from job_radar.db.models.candidate import CandidateJob
from job_radar.db.models.run import BoardRun, PipelineRun
from job_radar.services.detail_contracts import DetailRequest
from job_radar.services.detail_extractor import (
    DetailExtractor, clean_html_to_text, description_is_valid,
)
from job_radar.services.normalization import NormalizationService

FIXTURES = Path(__file__).parent / "fixtures" / "detail_scope_20261121"
INDEX = json.loads((FIXTURES / "index.json").read_text())
SAMPLES = json.loads((FIXTURES / "samples.json").read_text())
EXPECTED = json.loads((FIXTURES / "expected.json").read_text())


class NoBrowser:
    async def fetch_board_html(self, *_args, **_kwargs):
        raise AssertionError("browser fallback must not run for recorded samples")


def replay_handler(request: httpx.Request) -> httpx.Response:
    entry = INDEX.get(f"{request.method} {request.url}")
    if entry is None:
        raise AssertionError(f"unrecorded request {request.method} {request.url}")
    body = (FIXTURES / "responses" / entry["file"]).read_bytes()
    return httpx.Response(entry["status"], headers=entry["headers"], content=body)


async def replay(sample, board_name=None):
    extractor = DetailExtractor(NoBrowser())

    async def no_infer(*_a, **_k):
        raise AssertionError("Job Ops inference must not run for recorded samples")

    extractor.fetch_jobops_infer_fallback = no_infer
    async with httpx.AsyncClient(transport=httpx.MockTransport(replay_handler)) as client:
        return await extractor.fetch_and_enrich(
            public_apply_url=sample["url"], board_name=board_name or sample["board"], title=sample["title"],
            family=sample["family"], provider_config=sample["cfg"] or {}, client=client,
        )


def test_fixture_set_covers_targets_and_controls():
    accepted = [u for u, e in EXPECTED.items() if e["accepted"]]
    rejected = [u for u, e in EXPECTED.items() if not e["accepted"]]
    assert len(SAMPLES) == 24 and len(accepted) == 20 and len(rejected) == 4
    assert all(s["err"] for s in SAMPLES), "every sample failed in production before this fix"


@pytest.mark.asyncio
@pytest.mark.parametrize("sample", SAMPLES, ids=lambda s: f"{s['board']}-{s['url'].rsplit('/', 2)[-2][:24]}")
async def test_recorded_production_failures_replay_to_expected_outcome(sample):
    result = await replay(sample)
    expected = EXPECTED[sample["url"]]
    accepted = bool(not result.error_code and result.description
                    and description_is_valid(result.description, title=sample["title"], board_name=sample["board"]))
    assert accepted is expected["accepted"]
    assert result.error_code == expected["error_code"]
    if accepted:
        assert len(result.description) > 1500
        assert result.title


@pytest.mark.parametrize("url", [u for u, e in EXPECTED.items() if not e["accepted"]])
def test_rejection_controls_are_real_non_jobs(url):
    """Controls stay rejected: Workday "NA" body, talent-community pools, future pools."""
    sample = next(s for s in SAMPLES if s["url"] == url)
    assert sample["board"] in {"JioStar", "Sourcegraph", "Camunda", "Druva"}
    assert EXPECTED[url]["error_code"] in {"description_invalid", "future_pool"}


@pytest.mark.asyncio
@pytest.mark.parametrize("board", ["Marriott Tech", "McD"])
async def test_talent500_scope_uses_board_name_not_provider_company(board):
    """Production passed the provider company ("Marriott Tech Accelerator"), so board rules never ran."""
    sample = next(s for s in SAMPLES if s["board"] == board)
    assert sample["company"] != board
    assert (await replay(sample)).error_code is None
    if board == "Marriott Tech":
        # Marriott's template still needs its board rules; McD now also passes the
        # generic validator, but must not depend on the unscoped path.
        assert (await replay(sample, board_name=sample["company"])).error_code == "description_invalid"


@pytest.mark.asyncio
async def test_ingestion_scopes_by_board_record_and_keeps_provider_company(db_session: AsyncSession):
    sample = next(s for s in SAMPLES if s["board"] == "Marriott Tech")
    session_factory = async_sessionmaker(db_session.bind, expire_on_commit=False)
    db_session.add_all([
        Board(board_id="scope-marriott", name="Marriott Tech", family="talent500", status="reviewed"),
        PipelineRun(pipeline_id="scope-pipe", trigger="manual", status="running", total_boards=1),
        BoardRun(board_run_id="scope-run", pipeline_id="scope-pipe", board_id="scope-marriott", stage="running", outcome="in_progress"),
    ])
    await db_session.commit()

    class ReplayExtractor:
        async def fetch_and_enrich(self, public_apply_url, board_name, title, **kwargs):
            assert board_name == "Marriott Tech"
            return await replay({**sample, "url": public_apply_url, "title": title}, board_name=board_name)

    service = NormalizationService(session_factory=session_factory, detail_extractor=ReplayExtractor())
    candidate = ExtractedCandidate(title=sample["title"], company=sample["company"], location="Hyderabad, India",
                                   raw_url=sample["url"], fingerprint="scope-marriott-30468", extra_payload={})
    await service.ingest_candidates("scope-marriott", "scope-run", [candidate], family="talent500", provider_config={})
    async with session_factory() as session:
        job = (await session.execute(select(CandidateJob).where(CandidateJob.board_id == "scope-marriott"))).scalar_one()
    assert job.company == "Marriott Tech Accelerator"
    assert job.detail_enrichment_status == "succeeded" and job.detail_enrichment_error_code is None
    assert "Responsibilities" in job.description and len(job.description) > 1500


@pytest.mark.asyncio
async def test_manual_retry_scopes_by_board_record(db_session: AsyncSession, monkeypatch):
    from job_radar.api.v1 import jobs as jobs_api

    sample = next(s for s in SAMPLES if s["board"] == "McD")
    db_session.add(Board(board_id="scope-mcd", name="McD", family="talent500", status="reviewed"))
    await db_session.flush()
    revision = BoardRevision(board_id="scope-mcd", revision_number=1, status="reviewed", config_json={"target_url": "https://talent500.com/joblist/"})
    db_session.add(revision)
    await db_session.flush()
    board = await db_session.get(Board, "scope-mcd")
    board.current_revision_id = revision.revision_id
    job = CandidateJob(board_id="scope-mcd", title=sample["title"], company=sample["company"], location="Hyderabad, India",
                       public_apply_url=sample["url"], canonical_url_hash="scope-mcd-hash", identity_key="scope-mcd-id",
                       detail_enrichment_status="failed", detail_enrichment_attempts=1, detail_enrichment_error_code="description_invalid")
    db_session.add(job)
    await db_session.commit()
    seen = []

    class ReplayExtractor:
        async def fetch_and_enrich(self, public_apply_url, board_name, title, **kwargs):
            seen.append(board_name)
            return await replay({**sample, "url": public_apply_url, "title": title}, board_name=board_name)

    monkeypatch.setattr(jobs_api, "detail_extractor", ReplayExtractor())
    await jobs_api.retry_enrichment(job.candidate_id, db=db_session)
    await db_session.refresh(job)
    assert seen == ["McD"]
    assert job.detail_enrichment_status == "succeeded" and job.detail_enrichment_error_code is None
    assert job.company == "McDonalds in India"


@pytest.mark.asyncio
async def test_talent500_identity_binds_slug_not_generic_listing_title():
    """TMUS listings carry generic grades ("Engineer, Software"); the slug is the record identity."""
    from job_radar.services.talent500_detail import fetch_talent500_detail

    sample = next(s for s in SAMPLES if s["board"] == "TMUS")
    entry = next(v for k, v in INDEX.items() if "prod-warmachine.talent500.co" in k and "T500-30251" in k)
    payload = json.loads((FIXTURES / "responses" / entry["file"]).read_bytes())
    assert payload["title"] != sample["title"]

    async def run(body):
        transport = httpx.MockTransport(lambda request: httpx.Response(200, json=body))
        async with httpx.AsyncClient(transport=transport) as client:
            req = DetailRequest("talent500", sample["url"], "TMUS", sample["title"], {})
            return await fetch_talent500_detail(req, client)

    assert (await run(payload)).error_code is None
    assert (await run({**payload, "slug": "other-role-hyderabad-T500-99999"})).error_code == "identity_mismatch"
    assert (await run({**payload, "job_code": "T500-99999"})).error_code == "identity_mismatch"
    assert (await run({k: v for k, v in payload.items() if k != "slug"})).error_code == "identity_mismatch"


def test_apple_suffixed_job_number_must_match_hydration():
    from job_radar.services.apple_detail import parse_apple_detail

    sample = next(s for s in SAMPLES if s["board"] == "Apple")
    entry = next(v for k, v in INDEX.items() if "jobs.apple.com" in k)
    page = (FIXTURES / "responses" / entry["file"]).read_text()
    assert parse_apple_detail(page, sample["url"]).error_code is None
    other = sample["url"].replace("200692176-0321", "200692176-0999")
    assert parse_apple_detail(page, other).error_code == "invalid_payload"
    assert parse_apple_detail(page, sample["url"].replace("200692176-0321", "200692176-03x1")).error_code == "invalid_detail_url"


def test_mattel_escaped_listing_title_matches_page_title():
    from job_radar.services.mattel_detail import parse_mattel_detail

    sample = next(s for s in SAMPLES if s["board"] == "Mattel")
    assert "&amp;" in sample["title"]
    entry = next(v for k, v in INDEX.items() if "jobs.mattel.com" in k)
    page = (FIXTURES / "responses" / entry["file"]).read_text()
    req = DetailRequest("custom", sample["url"], "Mattel", sample["title"], {})
    assert parse_mattel_detail(page, req).error_code is None
    wrong = DetailRequest("custom", sample["url"], "Mattel", "Sr Electronic Engineer Hyderabad, Telangana 10/08/2026", {})
    assert parse_mattel_detail(page, wrong).error_code == "identity_mismatch"


def test_tesco_normalized_title_identity_and_company_only_body():
    from job_radar.services.tesco_detail import parse_tesco_detail

    sample = next(s for s in SAMPLES if "Technical-Programme-Manager" in s["url"])
    entry = next(v for k, v in INDEX.items() if "Technical-Programme-Manager" in k)
    page = (FIXTURES / "responses" / entry["file"]).read_text()
    ok = parse_tesco_detail(page, DetailRequest("avature", sample["url"], "Tesco", sample["title"], {}))
    assert ok.error_code is None and ok.title == "Technical Programme Manager (Cyber)."
    other = parse_tesco_detail(page, DetailRequest("avature", sample["url"], "Tesco", "Technical Programme Manager Data", {}))
    assert other.error_code == "identity_mismatch"


@pytest.mark.parametrize(("text", "valid"), [
    # Amazon: candidate-directed duty prose that also mentions "our company".
    ("Description\n" + "AWS builds databases for customers around the world at very large scale. " * 3
     + "\nAs a software development manager on the DynamoDB team, you will lead a team of engineers "
       "to build reliable systems and work with our company leaders.\n", True),
    # Company narrative with action verbs but no candidate-directed duty stays invalid.
    ("About Us\n" + "Our company builds and delivers products that support millions of customers. " * 4
     + "\nOur teams develop and maintain platforms across the world.\n", False),
    # Second-person but no duty verb ("you will join") stays invalid.
    ("Overview\n" + "We are a fast-growing company with offices in many cities and countries. " * 4
     + "\nYou will join a friendly and diverse community of people.\n", False),
    # "About Team" is the role's team, not company boilerplate.
    ("Responsibilities\nWhat you'll do...\nAbout Team\n"
     "As an engineer with the platform team, you'll help design and develop API gateway products used across "
     "the business every day.\n" + "Further context about the platform and its customers is provided here. " * 2, True),
    # Benefits list bullets stay invalid even with list markers preserved.
    ("Benefits\n• We provide health insurance for you and your family\n• We support learning with an annual budget\n"
     + "Join a supportive and inclusive culture that values every person on the team. " * 3, False),
])
def test_validator_new_boundaries(text, valid):
    assert description_is_valid(text) is valid


def test_list_items_survive_cleaning_as_bullets():
    raw = ("<p>Intro paragraph that explains the team and product in a little detail.</p>"
           "<ul><li><p>Design and build scalable backend services for the platform</p></li>"
           "<li>Develop and maintain REST APIs used by many internal teams</li></ul>")
    text = clean_html_to_text(raw)
    assert "• Design and build scalable backend services for the platform" in text
    assert "• Develop and maintain REST APIs used by many internal teams" in text


@pytest.mark.asyncio
async def test_reobserved_failed_row_with_valid_stale_text_is_reenriched(db_session: AsyncSession):
    """A failed row whose stored text now passes validation used to be counted as
    success without being re-enriched, staying failed forever (production 2026-11-21:
    106 rows, e.g. Databricks gh_jid=7955601002)."""
    from job_radar.services.normalization import compute_url_hash

    sample = next(s for s in SAMPLES if "gh_jid=7955601002" in s["url"])
    session_factory = async_sessionmaker(db_session.bind, expire_on_commit=False)
    stale = (await replay(sample)).description
    assert description_is_valid(stale, title=sample["title"], board_name="Databricks")
    db_session.add_all([
        Board(board_id="stale-dbx", name="Databricks", family="greenhouse", status="reviewed"),
        PipelineRun(pipeline_id="stale-pipe", trigger="manual", status="running", total_boards=1),
        BoardRun(board_run_id="stale-run", pipeline_id="stale-pipe", board_id="stale-dbx", stage="running", outcome="in_progress"),
        CandidateJob(board_id="stale-dbx", title=sample["title"], company="Databricks", location="Bengaluru, India",
                     public_apply_url=sample["url"], canonical_url_hash=compute_url_hash(sample["url"]),
                     identity_key="stale-dbx-id", description=stale, detail_enrichment_status="failed",
                     detail_enrichment_attempts=184, detail_enrichment_error_code="description_invalid"),
    ])
    await db_session.commit()
    calls = []

    class ReplayExtractor:
        async def fetch_and_enrich(self, public_apply_url, board_name, title, **kwargs):
            calls.append(public_apply_url)
            return await replay({**sample, "url": public_apply_url, "title": title}, board_name=board_name)

    service = NormalizationService(session_factory=session_factory, detail_extractor=ReplayExtractor())
    candidate = ExtractedCandidate(title=sample["title"], company="Databricks", location="Bengaluru, India",
                                   raw_url=sample["url"], fingerprint="stale-dbx-fp", extra_payload={})
    result = await service.ingest_candidates("stale-dbx", "stale-run", [candidate], family="greenhouse",
                                             provider_config=sample["cfg"])
    async with session_factory() as session:
        job = (await session.execute(select(CandidateJob).where(CandidateJob.board_id == "stale-dbx"))).scalar_one()
    assert calls == [sample["url"]]
    assert job.detail_enrichment_attempts == 185
    assert job.detail_enrichment_status == "succeeded" and job.detail_enrichment_error_code is None
    assert result.enrichment_succeeded == 1 and result.enrichment_failed == 0
