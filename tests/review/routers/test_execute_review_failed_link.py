"""phaze-gj5rw (review R1 F2): an ended Execute batch with failed renames links to where they can be reviewed again.

``batch_terminal_message.html`` is the one sentence both the stream's terminal event and an ended card render, so
the link is tested on it: present for every end with a failure, absent when nothing failed.
"""

from __future__ import annotations

from bs4 import BeautifulSoup
import pytest

from phaze.routers.execution import templates


def _render(status: str, *, total: int, completed: int, failed: int) -> BeautifulSoup:
    html = templates.get_template("execution/partials/batch_terminal_message.html").render(
        status=status, total=total, completed=completed, failed=failed
    )
    return BeautifulSoup(html, "html.parser")


@pytest.mark.parametrize(("status", "completed", "failed"), [("complete_with_errors", 2, 1), ("cancelled", 0, 3)])
def test_an_end_with_failures_links_to_the_blocked_tab(status: str, completed: int, failed: int) -> None:
    soup = _render(status, total=completed + failed, completed=completed, failed=failed)

    link = soup.select_one("[data-review-failed-link]")
    assert link is not None
    assert link["href"] == "/s/rename?status=blocked"
    assert link.get_text(strip=True) == "Review the failed renames"
    assert soup.select_one('a[href="/s/audit"]') is not None, "the Audit Log link stays"


@pytest.mark.parametrize("status", ["complete", "cancelled"])
def test_an_end_with_no_failure_has_no_review_link(status: str) -> None:
    soup = _render(status, total=2, completed=2, failed=0)

    assert soup.select_one("[data-review-failed-link]") is None
