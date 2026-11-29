"""Reading a story file while it is being saved.

What broke. On Windows, a read that landed just as `MemoryStore.write` swapped the new file in was refused with a sharing
violation. write() already retried; read() did not, so a page loading during an autosave got a server error. The browser suite
failed this way twice (its world-builder autosave case reads the premise while the builder saves it).

 1) a refused read is tried again and returns the file
 2) a file that stays refused still raises, after a bounded number of tries
 3) a missing file is still ""
"""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
WORK = Path(tempfile.mkdtemp(prefix="cr-readrace-"))
os.environ["CODERAIN_HOME"] = str(WORK)

from coderain.memory import Library                                          # noqa: E402

lib = Library(WORK / "lib")
store = lib.store(lib.create_story("Race", "A ferry town."))
store.write("premise.md", "# Premise\n\nA ferry town.\n")
real = Path.read_text
calls = []


def refusing(times):
    def read_text(self, *a, **k):
        if self.name == "premise.md":
            calls.append(1)
            if len(calls) <= times:
                raise PermissionError(13, "sharing violation")
        return real(self, *a, **k)
    return read_text


try:
    Path.read_text = refusing(3)
    assert store.read("premise.md") == "# Premise\n\nA ferry town.\n" and len(calls) == 4, len(calls)
    print("1. a refused read is tried again")
    calls.clear()
    Path.read_text = refusing(1000)
    try:
        store.read("premise.md")
        raise AssertionError("a file that stays refused was read as something")
    except PermissionError:
        pass
    assert len(calls) == 10, len(calls)
    print("2. a file that stays refused raises after 10 tries")
finally:
    Path.read_text = real
assert store.read("no-such-file.md") == ""
print("3. a missing file is empty")
print("\nREAD WHILE WRITING TESTS PASSED")
