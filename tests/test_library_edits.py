"""The roles and the skills of the library change by revisions, which their author or a master makes, and leave it
when retired: no Admin finds or takes them any more, and their history stays.
"""

import sqlite3
import struct
from pathlib import Path

import pytest
from test_daemon import ME, swarm  # noqa: F401  the fixture
from test_master import call, master  # noqa: F401  the fixture

from f9_swarm.swarm.board import BoardError
from f9_swarm.swarm.library import Library

FRONT = Path(__file__).resolve().parents[1] / "f9_swarm" / "web" / "front.html"
OLD_ROLES = """CREATE TABLE roles (
    id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, like TEXT NOT NULL, description TEXT NOT NULL,
    prompt TEXT NOT NULL, models TEXT NOT NULL DEFAULT '[]', source TEXT NOT NULL, forum TEXT NOT NULL DEFAULT '',
    user TEXT NOT NULL DEFAULT '', created REAL NOT NULL, hires INTEGER NOT NULL DEFAULT 0
)"""


def test_a_role_changes_by_revisions_and_leaves_the_library_when_retired(tmp_path):
    library = Library(tmp_path / "library.db")
    library.add("root-expert", "worker", "Knows ROOT.", "Fills histograms with ROOT.", source="user", user="bob")
    library.add("root-tester", "worker", "Tests ROOT code.", "Runs the histograms' tests.", source="user", user="bob")
    library.add("tester", "worker", "Tests.", "You test.", source="specialists")
    assert [revision["revision"] for revision in library.history("role", "root-expert")] == [1]
    if library.vectors:  # every role embedded
        library.store_vectors([(item, struct.pack("2f", 1, 0)) for item, _ in library.unembedded(10)], "embedder")
    edited = "Books and closes TTrees of ROOT, in ROOT 6."
    assert library.revise("role", "root-expert", "bob", "", edited, note="TTrees too") == 2
    found = library.get("root-expert")
    assert (found["prompt"], found["revision"], found["description"]) == (edited, 2, "Knows ROOT.")
    if library.vectors:  # embedded anew, as it is now
        assert [text.split(",")[0] for _, text in library.unembedded(10)] == ["root-expert"]
    assert [(item["revision"], item["note"], item["by"]) for item in library.history("role", "root-expert")] == [
        (2, "TTrees too", "bob"), (1, "", "bob"),
    ]  # fmt: skip
    assert library.history("role", "root-expert")[1]["text"] == "Fills histograms with ROOT."  # the first stays
    assert [role["name"] for role in library.search("TTrees")] == ["root-expert"]  # its new words are found
    assert library.search("Fills") == []  # and its old ones no more
    with pytest.raises(ValueError, match="comes from a file"):
        library.revise("role", "tester", "jang", "", "Other")
    library.retire("role", "root-expert", "bob", "a duplicate")
    assert [role["name"] for role in library.roles()] == ["root-tester", "tester"]
    assert library.get("root-expert")["retired_why"] == "a duplicate"
    assert {role["name"] for role in library.roles(retired=True)} == {"root-expert", "root-tester", "tester"}
    assert [role["name"] for role in library.search("ROOT", k=1)] == ["root-tester"]  # the retired leave no gap
    library.retire("role", "root-expert", "")  # back
    assert library.get("root-expert")["retired"] is None
    with pytest.raises(ValueError, match="comes from a file"):
        library.retire("role", "tester", "jang")
    library.add_skill("root-histos", "Histograms.", "Book them.", source="user", user="bob")
    assert library.revise("skill", "root-histos", "bob", "Histograms, closed.", "Book them, then close them.") == 2
    assert library.get_skill("root-histos")["instructions"] == "Book them, then close them."
    library.close()


def test_a_library_kept_before_revisions_gets_them_as_it_opens(tmp_path):
    path = tmp_path / "library.db"
    db = sqlite3.connect(path)
    db.execute(OLD_ROLES)
    db.execute(
        "INSERT INTO roles (name, like, description, prompt, source, user, created) VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("root-expert", "worker", "Knows ROOT.", "Books histograms.", "admin", "ann", 1.0),
    )
    db.commit()
    db.close()
    library = Library(path)
    found = library.get("root-expert")
    assert (found["revision"], found["retired"]) == (1, None)
    assert [(item["revision"], item["text"], item["by"]) for item in library.history("role", "root-expert")] == [
        (1, "Books histograms.", "ann"),
    ]  # fmt: skip
    assert library.revise("role", "root-expert", "ann", "", "Books TTrees.") == 2
    library.close()


def test_its_author_or_a_master_edits_and_retires_a_role_or_a_skill_and_no_admin_takes_a_retired_one(master):  # noqa: F811
    daemon = master.daemon
    carol = daemon.board.user_token("carol")  # neither its author nor a master
    role = {"name": "root-expert", "like": "worker", "description": "Knows ROOT.", "prompt": "Books histograms."}
    assert call(master, master.bob, "/api/library/roles", role).status_code == 200
    seen = call(master, carol, "/api/library/roles/root-expert").json()
    assert not seen["editable"] and seen["history"][0]["revision"] == 1
    assert call(master, master.bob, "/api/library/roles/root-expert").json()["editable"]
    edit = {"description": "Knows ROOT well.", "prompt": "Books and closes TTrees.", "note": "TTrees"}
    assert call(master, carol, "/api/library/roles/root-expert", edit).status_code == 403
    assert call(master, master.bob, "/api/library/roles/root-expert", edit).json()["revision"] == 2
    again = call(master, master.mine, "/api/library/roles/root-expert", {**edit, "prompt": "Closes TTrees."}).json()
    assert again["revision"] == 3 and [item["by"] for item in again["history"]] == [ME, "bob", "bob"]  # a master too
    assert call(master, master.bob, "/api/library/roles/root-expert", {**edit, "prompt": " "}).status_code == 400
    page = call(master, carol, "/api/library").json()
    assert {role["name"]: role["editable"] for role in page["roles"]} == {"root-expert": False}
    # Retired, no Admin finds it nor hires it; a master brings it back.
    hub = daemon.hub_of(master.forum)
    assert [role["name"] for role in hub.crew.library_search("TTrees")] == ["root-expert"]
    assert call(master, carol, "/api/library/roles/root-expert/retire", {"reason": "mine"}).status_code == 403
    retired = call(master, master.bob, "/api/library/roles/root-expert/retire", {"reason": "a duplicate"}).json()
    assert retired["retired_by"] == "bob" and retired["retired_why"] == "a duplicate"
    assert hub.crew.library_search("TTrees") == []
    with pytest.raises(BoardError, match="was retired"):
        hub.crew.role_spec("root-expert")
    assert call(master, master.mine, "/api/library/roles/root-expert/restore", {}).json()["retired"] is None
    assert hub.crew.role_spec("root-expert") == ("worker", "Closes TTrees.")  # the latest revision
    assert call(master, carol, "/api/library").json()["roles"][0]["retired"] is None
    # A role of a specialists file changes in its file alone.
    daemon.library.add("tester", "worker", "Tests.", "You test.", source="specialists")
    assert call(master, master.mine, "/api/library/roles/tester", edit).status_code == 403
    # A skill as a role.
    skill = {"name": "root-histos", "description": "Histograms.", "instructions": "Book them."}
    assert call(master, master.bob, "/api/library/skills", skill).status_code == 200
    changed = call(master, master.bob, "/api/library/skills/root-histos", {"description": "Histograms, closed.",
                                                                         "instructions": "Book, then close."})  # fmt: skip
    assert changed.json()["revision"] == 2
    call(master, master.bob, "/api/library/skills/root-histos/retire", {"reason": "old"})
    assert call(master, master.bob, "/api/library/skills", skill).status_code == 400  # a name is one skill for good
    with pytest.raises(BoardError, match="was retired"):
        hub.crew.take_skill("root-histos")
    assert call(master, master.bob, "/api/library/skills/nothing").status_code == 404
    assert call(master, master.bob, "/api/library/roles/root-histos/retire", {}).status_code == 404


def test_the_library_tab_opens_each_role_and_skill_with_its_revisions():
    page = FRONT.read_text()
    assert 'parts[1] ? viewLibraryEntry(parts[1], decodeURIComponent(parts[2] || "")) : viewLibrary()' in page
    view = page[page.index("async function viewLibraryEntry(") : page.index("// The author of a role or a skill")]
    for part in ('id="edit-entry"', "promptDiff(before.text, revision.text)", "data-retire-entry=", "entry.editable"):
        assert part in view
    assert '<a href="#/library/role/${encodeURIComponent(role.name)}">' in page and "libraryState(role)" in page
