"""`Index.md` (docs/M4.md §3.5) and which conversations are only in the archive."""

from __future__ import annotations

import errno
import json
import os
import re
import shutil
import time
from pathlib import Path
from urllib.parse import unquote

import pytest
from conversations import FIRST_MS, SID, SID2, archive_once, conversation, counts, grow, put_beside
from transcripts import DAY_MS

from session_ledger import archive

NAME = "proj/2026-12-14 1638 d6d2f2e1"


@pytest.fixture
def projects(isolated) -> Path:
    isolated.paths.projects_dir.mkdir(parents=True)
    return isolated.paths.projects_dir


@pytest.fixture
def folder(isolated) -> Path:
    return isolated.paths.archive_dir


@pytest.fixture(autouse=True)
def utc():
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("TZ", "UTC")
        time.tzset()
        yield
    time.tzset()


def index(folder: Path) -> str:
    return (folder / "Index.md").read_text()


def line(folder: Path, sid: str = SID) -> str:
    (found,) = [x for x in index(folder).splitlines() if sid[:8] in x]
    return found


def sid(number: int) -> str:
    return f"{number:08d}-0000-4000-8000-000000000000"


def test_the_index(isolated, projects, folder) -> None:
    conversation(projects, sid(1), text="first")
    conversation(projects, sid(2), text="second", first_ms=FIRST_MS + DAY_MS)
    conversation(projects, sid(3), text="other", cwd="/x/Another one")
    archive_once(isolated)
    assert index(folder) == """\
# Claude archive

3 conversations. session-ledger writes this list; changes made to it are lost.

## Another one

- 14 Dec 2026, 16:38 · [other 0](Another%20one/2026-12-14%201638%2000000003.md) · [exact copy](Another%20one/2026-12-14%201638%2000000003.zip)

## proj

- 15 Dec 2026, 16:38 · [second 0](proj/2026-12-15%201638%2000000002.md) · [exact copy](proj/2026-12-15%201638%2000000002.zip)
- 14 Dec 2026, 16:38 · [first 0](proj/2026-12-14%201638%2000000001.md) · [exact copy](proj/2026-12-14%201638%2000000001.zip)
"""


def test_every_link_leads_to_a_file(isolated, projects, folder) -> None:
    for i, cwd in enumerate(["/x/a (b) [c]", "/x/Grüße 🎉 #1?", "/x/100% <b>", "/x/`tick` _u_*", None]):
        conversation(projects, sid(i), cwd=cwd, text="[x](y) <b> `c`")
    archive_once(isolated)
    links = re.findall(r"\]\(([^)]*)\)", index(folder).replace("\\[x\\](y)", ""))
    assert len(links) == 10 and all((folder / unquote(link)).is_file() and " " not in link for link in links)
    assert "## a (b) \\[c\\]\n" in index(folder) and "## 100% \\<b\\>\n" in index(folder)


def test_the_title_follows_the_conversation(isolated, projects, folder) -> None:
    path = conversation(projects)
    archive_once(isolated)
    with path.open("ab") as f:
        f.write(json.dumps({"type": "custom-title", "customTitle": "A better title"}).encode() + b"\n")
    archive_once(isolated)
    assert "[A better title](" in line(folder)


def test_it_is_written_only_when_something_changed(isolated, projects, folder) -> None:
    path = conversation(projects)
    archive_once(isolated)
    os.utime(folder / "Index.md", ns=(1, 1))
    archive_once(isolated)
    grow(path)  # the same title, date and files
    archive_once(isolated)
    assert (folder / "Index.md").stat().st_mtime_ns == 1
    (folder / "Index.md").unlink()
    archive_once(isolated)
    assert "1 conversation." in index(folder)


# ------------------------------------------------------------------ what happened to the original


def test_only_in_the_archive(isolated, projects, folder) -> None:
    path = conversation(projects)
    conversation(projects, SID2)
    archive_once(isolated)
    path.unlink()
    report = archive_once(isolated)
    assert (counts(report), report.only_in_archive) == ((0, 0, 1, 0), 1)
    assert line(folder).endswith(" · only in the archive") and "only" not in line(folder, SID2)
    conversation(projects)
    archive_once(isolated)
    assert "only" not in line(folder)


@pytest.mark.parametrize("content,shown", [
    ({"v": 1, "reason": "delete", "releasedAt": 1}, "deleted in the app"),
    ({"v": 1, "reason": "moved", "releasedAt": 1}, "only in the archive"),
    (["delete"], "only in the archive"),
    (None, "only in the archive"),
])
def test_deleted_in_the_app(isolated, projects, folder, content, shown) -> None:
    path = conversation(projects)
    archive_once(isolated)
    path.unlink()
    marker = path.with_name(f"{SID}.desktop-released.json")
    marker.write_text("{broken" if content is None else json.dumps(content))
    report = archive_once(isolated)
    assert line(folder).endswith(f" · {shown}") and report.only_in_archive == 1


def test_a_marker_beside_an_existing_original_says_nothing(isolated, projects, folder) -> None:
    path = conversation(projects)
    path.with_name(f"{SID}.desktop-released.json").write_text('{"reason": "delete"}')
    archive_once(isolated)
    assert line(folder).endswith(".zip)")


def test_an_original_that_cannot_be_read_is_not_gone(isolated, projects, folder) -> None:
    conversation(projects)
    archive_once(isolated)
    (projects / "-Users-USER-proj").chmod(0)
    try:
        report = archive.run(isolated.paths, isolated.home)
    finally:
        (projects / "-Users-USER-proj").chmod(0o700)
    assert report.failed == [("-", "unlistable")] and report.only_in_archive == 0
    assert "only" not in line(folder)


def test_an_emptied_original_is_gone(isolated, projects, folder) -> None:
    path = conversation(projects)
    archive_once(isolated)
    path.write_bytes(b"")
    report = archive_once(isolated)
    assert (report.empty, report.only_in_archive) == (1, 1) and line(folder).endswith("only in the archive")


def test_older_copies_are_linked(isolated, projects, folder) -> None:
    path = conversation(projects)
    for hour, text in enumerate(("rewritten", "and again"), 1):
        archive_once(isolated)
        conversation(projects, text=text, mtime_ms=FIRST_MS + hour * 3_600_000)
    archive_once(isolated)
    assert path.exists()
    base = "proj/2026-12-14%201638%20d6d2f2e1"
    assert line(folder).endswith(f"[exact copy]({base}.zip) · [older copy 1]({base}%20older-1.zip) · [older copy 2]({base}%20older-2.zip)")


# ------------------------------------------------------------------ removed by the user


def test_a_conversation_the_user_removed_everywhere_leaves_no_title(isolated, projects, folder) -> None:
    path = conversation(projects, text="private title")
    conversation(projects, SID2)
    archive_once(isolated)
    path.unlink()
    (folder / f"{NAME}.zip").unlink()
    (folder / f"{NAME}.md").unlink()
    report = archive_once(isolated)
    assert report.only_in_archive == 0
    assert "private title" not in index(folder) and "private title" not in (folder / archive.STATE_NAME).read_text()
    assert "1 conversation." in index(folder)


def test_files_the_user_left_stay_listed(isolated, projects, folder) -> None:
    path = conversation(projects)
    archive_once(isolated)
    path.unlink()
    (folder / f"{NAME}.zip").unlink()
    archive_once(isolated)
    assert "[hello 0](" in line(folder) and "exact copy" not in line(folder) and (folder / f"{NAME}.md").exists()


def test_files_deleted_while_the_original_exists_are_made_again(isolated, projects, folder) -> None:
    conversation(projects)
    archive_once(isolated)
    shutil.rmtree(folder / "proj")
    assert counts(archive_once(isolated)) == (0, 1, 0, 0)
    assert (folder / f"{NAME}.md").exists() and (folder / f"{NAME}.zip").exists()


def test_a_renamed_subfolder(isolated, projects, folder) -> None:
    path = conversation(projects)
    archive_once(isolated)
    (folder / "proj").rename(folder / "My project")
    path.unlink()
    archive_once(isolated)
    assert "## My project\n" in index(folder) and "## proj\n" not in index(folder)
    assert (folder / "My project" / "2026-12-14 1638 d6d2f2e1.md").exists() and not (folder / "proj").exists()


# ------------------------------------------------------------------ problems


def test_an_index_that_cannot_be_written(isolated, projects, folder) -> None:
    conversation(projects)
    write = archive.write_private

    def refuse(path, data):
        if path.name == "Index.md":
            raise PermissionError(errno.EACCES, "no")
        write(path, data)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(archive, "write_private", refuse)
        report = archive_once(isolated)
    assert (counts(report), report.readable_failed) == ((1, 0, 0, 0), [("-", "index_io")])
    archive_once(isolated)
    assert "1 conversation." in index(folder)


def test_a_conversation_without_a_readable_file(isolated, projects, folder) -> None:
    from session_ledger import readable

    conversation(projects)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(readable, "render", lambda *a: 1 / 0)
        archive_once(isolated)
    assert line(folder) == ("- 14 Dec 2026, 16:38 · no readable file · "
                            "[exact copy](proj/2026-12-14%201638%20d6d2f2e1.zip)")


def test_files_beside_the_conversation_do_not_show(isolated, projects, folder) -> None:
    path = conversation(projects, beside={"tool-results/a.md": b"# not mine"})
    put_beside(path, "Index.md", b"x")
    archive_once(isolated)
    assert index(folder).count("](") == 2
