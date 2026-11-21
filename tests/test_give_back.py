"""A subforum's accepted work goes back into the checkout it came from when it ends: once, only what is new, and never
over lines its owner changed since.
"""

import subprocess
from pathlib import Path

from f9_swarm.swarm import forums

GIT = ["-c", "user.name=t", "-c", "user.email=t@t"]


def commit(folder: Path, files: dict[str, str | None], message: str) -> None:
    """Write `files` in the checkout `folder`, None removing one, and commit them."""
    for name, text in files.items():
        if text is None:
            (folder / name).unlink()
        else:
            (folder / name).write_text(text)
    subprocess.run(["git", "-C", str(folder), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(folder), *GIT, "commit", "-q", "-m", message], check=True)


def test_a_subforums_accepted_work_goes_into_its_checkout_once_and_never_over_its_owners_lines(tmp_path):
    checkout = tmp_path / "project"
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)
    commit(checkout, {"a.py": "x = 1\ny = 1\n", "old.txt": "old\n"}, "Start")
    (tmp_path / "forums").mkdir()
    directory = tmp_path / "forums" / "loss"
    assert forums.make_folder(directory, checkout, {})
    repo = directory / "repo"
    work = tmp_path / "work"  # the integration branch, checked out as the hub does
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", "-q", "-b", "swarm/loss/integration", str(work), "HEAD"], check=True
    )
    assert forums.give_back(checkout, repo, "loss") == (True, "It has no accepted work your folder did not get yet")
    commit(work, {"a.py": "x = 2\ny = 1\n", "new.txt": "made\n", "old.txt": None}, "Accepted")
    commit(checkout, {"b.py": "z = 1\n"}, "Yours meanwhile")  # its owner went on: the work goes in all the same
    assert forums.give_back(checkout, repo, "loss") == (
        True,
        f"Its accepted work is applied in {checkout}: a.py, new.txt, old.txt",
    )
    assert (checkout / "a.py").read_text() == "x = 2\ny = 1\n" and (checkout / "new.txt").read_text() == "made\n"
    assert not (checkout / "old.txt").exists() and (checkout / "b.py").is_file()
    status = subprocess.run(["git", "-C", str(checkout), "status", "--short"], capture_output=True, text=True).stdout
    assert " M a.py" in status and "?? new.txt" in status  # changes, which its owner commits when they want
    assert forums.give_back(checkout, repo, "loss")[1] == "It has no accepted work your folder did not get yet"
    commit(work, {"a.py": "x = 2\ny = 2\n"}, "More, once it was opened again")
    assert forums.give_back(checkout, repo, "loss") == (True, f"Its accepted work is applied in {checkout}: a.py")
    assert (checkout / "a.py").read_text() == "x = 2\ny = 2\n"  # only what is new
    commit(work, {"c.py": "w = 1\n"}, "Taken by hand")
    subprocess.run(["git", "-C", str(checkout), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(checkout), *GIT, "commit", "-qm", "Yours"], check=True)
    subprocess.run(["git", "-C", str(checkout), "fetch", "-q", str(repo), "swarm/loss/integration"], check=True)
    subprocess.run(
        ["git", "-C", str(checkout), *GIT, "merge", "-q", "FETCH_HEAD", "-m", "Merged"], check=True
    )  # by hand
    assert forums.give_back(checkout, repo, "loss") == (True, f"Its accepted work is in {checkout} already")
    commit(work, {"a.py": "x = 3\ny = 3\n"}, "Again")
    (checkout / "a.py").write_text("x = 9\ny = 9\n")  # its owner changed those lines since
    went, said = forums.give_back(checkout, repo, "loss")
    assert not went and said.startswith(f"Its accepted work did not apply in {checkout} (")
    assert said.endswith(f"it is on the branch swarm/loss/integration, and in {directory / 'given.patch'}")
    assert (checkout / "a.py").read_text() == "x = 9\ny = 9\n"  # as they were
