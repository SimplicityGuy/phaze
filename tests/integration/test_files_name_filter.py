"""phaze-1yx8q (R2 F18): find a file on the Files page by part of its name.

The filter matches the name the File cell SHOWS (the last segment of ``current_path``) and the name the
file had when it was found (``original_filename``), as plain text: percent, underscore and backslash are
not wildcards. It never matches a folder name. It rides the same URL-carried state as the stage/status
lens, so a pager, a sort header and the filter bar all keep it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlsplit
import uuid

from bs4 import BeautifulSoup
import pytest

from phaze.models.file import FileRecord
from phaze.services.pipeline import get_files_page, normalize_name_filter


if TYPE_CHECKING:
    from httpx import AsyncClient
    from sqlalchemy.ext.asyncio import AsyncSession


pytestmark = pytest.mark.integration

_HX = {"HX-Request": "true", "HX-Target": "files-table-view"}


def _file(current: str, original: str | None = None) -> FileRecord:
    uid = uuid.uuid4()
    base = current.rsplit("/", 1)[-1]
    return FileRecord(
        agent_id="test-fileserver",
        id=uid,
        sha256_hash=uid.hex,
        original_path=f"/music/{uid.hex}/{original or base}",
        original_filename=original or base,
        current_path=current,
        file_type="mp3",
        file_size=1000,
    )


def _names(html: str) -> list[str]:
    soup = BeautifulSoup(html, "html.parser")
    return [td.select_one("span").get_text(strip=True) for td in soup.select("tr[data-record-row] .fm-name")]


@pytest.mark.parametrize(("raw", "expected"), [(None, None), ("", None), ("   ", None), ("  abc ", "abc"), ("x" * 400, "x" * 255)])
def test_normalize_name_filter(raw: str | None, expected: str | None) -> None:
    assert normalize_name_filter(raw) == expected


@pytest.mark.asyncio
async def test_name_matches_part_of_the_shown_name_ignoring_case(client: AsyncClient, session: AsyncSession) -> None:
    session.add_all([_file("/music/Sunrise Set.mp3"), _file("/music/other.mp3")])
    await session.commit()
    resp = await client.get("/pipeline/files?name=sunRISE", headers=_HX)
    assert resp.status_code == 200
    assert _names(resp.text) == ["Sunrise Set.mp3"]


@pytest.mark.asyncio
async def test_percent_and_underscore_are_plain_text(client: AsyncClient, session: AsyncSession) -> None:
    session.add_all([_file("/music/100%_live.mp3"), _file("/music/100xAlive.mp3"), _file("/music/back\\slash.mp3")])
    await session.commit()
    assert _names((await client.get("/pipeline/files?name=100%25_", headers=_HX)).text) == ["100%_live.mp3"]
    assert _names((await client.get("/pipeline/files?name=%25", headers=_HX)).text) == ["100%_live.mp3"]
    assert _names((await client.get("/pipeline/files?name=_", headers=_HX)).text) == ["100%_live.mp3"]
    assert _names((await client.get("/pipeline/files?name=k%5Cs", headers=_HX)).text) == ["back\\slash.mp3"]


@pytest.mark.asyncio
async def test_a_folder_name_is_not_a_name(client: AsyncClient, session: AsyncSession) -> None:
    session.add_all([_file("/archive/Coachella/track-one.mp3"), _file("/archive/other/Coachella-set.mp3")])
    await session.commit()
    assert _names((await client.get("/pipeline/files?name=coachella", headers=_HX)).text) == ["Coachella-set.mp3"]


@pytest.mark.asyncio
async def test_the_old_name_matches_and_the_row_says_so(client: AsyncClient, session: AsyncSession) -> None:
    session.add_all([_file("/music/New Title.mp3", original="old_demo_take.mp3"), _file("/music/demo live.mp3")])
    await session.commit()
    resp = await client.get("/pipeline/files?name=demo", headers=_HX)
    soup = BeautifulSoup(resp.text, "html.parser")
    rows = {r.select_one(".fm-name span").get_text(strip=True): r for r in soup.select("tr[data-record-row]")}
    assert set(rows) == {"New Title.mp3", "demo live.mp3"}
    assert "was old_demo_take.mp3" in rows["New Title.mp3"].get_text(" ", strip=True)
    assert "was " not in rows["demo live.mp3"].select_one(".fm-name").get_text(" ", strip=True)


@pytest.mark.asyncio
async def test_empty_result_says_what_was_searched_and_offers_clear(client: AsyncClient, session: AsyncSession) -> None:
    session.add(_file("/music/alpha.mp3"))
    await session.commit()
    soup = BeautifulSoup((await client.get("/pipeline/files?name=zzz%3Cb%3E", headers=_HX)).text, "html.parser")
    text = soup.get_text(" ", strip=True)
    assert "No files match" in text
    assert "zzz<b>" in text  # shown as text, autoescaped
    assert soup.select_one("b") is None
    clear = soup.select_one("#files-name-clear")
    assert clear is not None
    assert "name=" not in clear["hx-get"]


@pytest.mark.asyncio
async def test_the_name_rides_the_pager_sort_and_filter_bar(client: AsyncClient, session: AsyncSession) -> None:
    session.add_all([_file(f"/music/needle-{i:02d}.mp3") for i in range(12)] + [_file("/music/hay.mp3")])
    await session.commit()
    resp = await client.get("/s/files?name=needle&page_size=10&sort=file&order=asc", headers=_HX)
    soup = BeautifulSoup(resp.text, "html.parser")
    assert len(_names(resp.text)) == 10
    nxt = next(a for a in soup.select("[hx-get]") if "page=2" in a["hx-get"])
    assert parse_qs(urlsplit(nxt["hx-get"]).query)["name"] == ["needle"]
    sort_btn = next(b for b in soup.select("th button[hx-get]"))
    assert parse_qs(urlsplit(sort_btn["hx-get"]).query)["name"] == ["needle"]
    form = soup.find("form", id="status-filter-bar")
    field = form.select_one("input[name=name]")
    assert field is not None
    assert field["value"] == "needle"
    chip = soup.select_one("#files-filter-failed")
    assert parse_qs(urlsplit(chip["hx-get"]).query)["name"] == ["needle"]
    page2 = await client.get(nxt["hx-get"], headers=_HX)
    assert len(_names(page2.text)) == 2


@pytest.mark.asyncio
async def test_a_new_filter_submitted_from_the_form_has_no_page(client: AsyncClient, session: AsyncSession) -> None:
    """The form carries no ``page`` field, so a new filter starts at page 1 by construction."""
    resp = await client.get("/s/files?name=x", headers=_HX)
    form = BeautifulSoup(resp.text, "html.parser").find("form", id="status-filter-bar")
    assert form.select_one("[name=page]") is None


@pytest.mark.asyncio
async def test_a_whole_page_request_keeps_the_name(client: AsyncClient, session: AsyncSession) -> None:
    """Reload / Back: the full shell page at the pushed URL renders the filter text and the filtered rows."""
    session.add_all([_file("/music/keepme.mp3"), _file("/music/dropme.mp3")])
    await session.commit()
    resp = await client.get("/s/files?name=keepme")
    assert resp.status_code == 200
    soup = BeautifulSoup(resp.text, "html.parser")
    assert soup.select_one("input[name=name]")["value"] == "keepme"
    assert "keepme.mp3" in resp.text
    assert "dropme.mp3" not in resp.text


@pytest.mark.asyncio
async def test_service_filter_and_media_scope_combine(session: AsyncSession) -> None:
    session.add_all([_file("/music/combo-a.mp3"), _file("/music/combo-b.mp3")])
    await session.commit()
    page = await get_files_page(session, name="combo-a")
    assert [r.filename for r in page.rows] == ["combo-a.mp3"]
    assert (await get_files_page(session, name="combo", media_only=True)).rows


@pytest.mark.asyncio
async def test_an_over_long_name_is_refused_at_the_edge_on_the_fragment_route(client: AsyncClient) -> None:
    """wire_bounds rule 5/7: /pipeline/files bounds the text before any query runs (the box also has maxlength=255)."""
    assert (await client.get("/pipeline/files?name=" + "x" * 256, headers=_HX)).status_code == 422
    assert (await client.get("/pipeline/files?name=" + "x" * 255, headers=_HX)).status_code == 200
    # The rail route, which reads its own query string, truncates instead of failing the whole screen.
    assert (await client.get("/s/files?name=" + "x" * 400, headers=_HX)).status_code == 200


@pytest.mark.asyncio
async def test_the_box_keeps_the_raw_typed_text_while_the_filter_uses_the_trimmed_text(client: AsyncClient, session: AsyncSession) -> None:
    session.add_all([_file("/music/foo bar.mp3"), _file("/music/foobar.mp3")])
    await session.commit()
    resp = await client.get("/s/files?name=foo%20", headers=_HX)
    soup = BeautifulSoup(resp.text, "html.parser")
    assert soup.select_one("input[name=name]")["value"] == "foo "
    assert sorted(_names(resp.text)) == ["foo bar.mp3", "foobar.mp3"]
    resp = await client.get("/pipeline/files?name=foo%20", headers=_HX)
    assert BeautifulSoup(resp.text, "html.parser").select_one("input[name=name]")["value"] == "foo "
