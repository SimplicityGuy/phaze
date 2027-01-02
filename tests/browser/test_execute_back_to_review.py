"""phaze-ys1oo: the Execute dialog for files whose approved content Execute cannot confirm, in a real browser.

Three states: a mixed batch (one file moves, one goes back to review, one is held because another proposal of its file is
waiting), send-back only (the button says what it does, and its accessible name starts with its visible text), and held only
(Execute is off and says why, so no button does nothing).
"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import update

from phaze.models.file import FileRecord
from phaze.models.proposal import ProposalStatus, RenameProposal
from tests.browser.helpers import open_shell, settled


pytestmark = pytest.mark.browser

_HELD_REASON = "Another proposal for this file is waiting in Needs review. Decide that one first."


async def _rescan(seed: Any, proposal: RenameProposal, sha256: str) -> None:
    """What an in-place rescan leaves behind: the file's hash is new, the approval still names the old one."""
    await seed.session.execute(update(FileRecord).where(FileRecord.id == proposal.file_id).values(sha256_hash=sha256))
    await seed.session.commit()


async def _hold(seed: Any, proposal: RenameProposal) -> None:
    """A second proposal of the same file, waiting for review."""
    file = await seed.session.get(FileRecord, proposal.file_id)
    await seed.proposal(status=ProposalStatus.PENDING, file=file, proposed_filename="Waiting.mp3")


async def test_a_mixed_dialog_names_the_held_file_and_counts_only_what_the_click_does(page: Any, seed: Any) -> None:
    held, back, _plain = await seed.approved_proposals(3)
    await _hold(seed, held)
    await _rescan(seed, held, "d" * 64)
    await _rescan(seed, back, "e" * 64)
    await open_shell(page, "/s/apply")

    await page.locator('button[aria-label^="Review and execute 1"]').click()
    dialog = page.locator("#apply-confirm")
    await dialog.wait_for(state="visible")

    assert await dialog.locator("form[hx-post] button").text_content() == "Execute 1"
    assert await dialog.locator("[data-execute-back-file]").count() == 1
    held_rows = dialog.locator("[data-execute-held-file]")
    assert await held_rows.count() == 1
    assert _HELD_REASON in await held_rows.first.inner_text()
    assert "stays approved: 1 approved file" in await dialog.locator("[data-execute-held]").inner_text()
    assert await dialog.locator("[data-execute-backup]").is_visible(), "a file moves, so the backup advice stays"

    await dialog.locator("form[hx-post] button").click()
    await page.wait_for_selector("#apply-execute-response [sse-connect]", timeout=30_000)
    await settled(page)
    assert "1 file went back to review instead of moving" in await page.locator("#stage-workspace").inner_text()


async def test_with_only_files_to_send_back_the_button_says_so_and_the_dialog_gives_no_backup_advice(page: Any, seed: Any) -> None:
    (back,) = await seed.approved_proposals(1)
    await _rescan(seed, back, "e" * 64)
    await open_shell(page, "/s/apply")

    button = page.get_by_role("button", name="Send 1 back to review", exact=True)
    assert (await button.inner_text()).strip().lower() == "send 1 back to review", "the accessible name starts with the visible text"
    await button.click()
    dialog = page.locator("#apply-confirm")
    await dialog.wait_for(state="visible")
    assert await dialog.locator("form[hx-post] button").text_content() == "Send 1 back to review"
    assert await dialog.locator("[data-execute-backup]").count() == 0, "nothing moves, so there is no backup advice"
    assert "After the move" not in await dialog.inner_text()


async def test_with_only_held_files_execute_is_off_and_says_why(page: Any, seed: Any) -> None:
    (held,) = await seed.approved_proposals(1)
    await _hold(seed, held)
    await _rescan(seed, held, "d" * 64)
    await open_shell(page, "/s/apply")

    button = page.locator('button[aria-label^="Review and execute 0"]')
    await button.wait_for(state="visible")
    assert await button.is_disabled(), "a button here would do nothing"
    assert "cannot go back to review yet" in await page.locator("#apply-blocked-reason").inner_text()
    assert await page.locator("#apply-confirm").count() == 0 or not await page.locator("#apply-confirm").is_visible()
