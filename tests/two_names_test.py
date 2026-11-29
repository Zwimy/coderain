"""One person under two names, one with a title: "Master Renn" and "Renn" (D-083).

What broke. A fold that wrote "Captain Vesper" for the "Vesper" already on file made a second character: each held half of
what happened to her, and both competed for the same room in the prompt. The Duplicates dialog could merge them afterwards,
if the owner noticed.

 1) a titled name merges into the bare one, and a bare name into the titled one, and the other name becomes an alias, so a
    later mention by that name brings the character into play
 2) two titled names are two people ("Mr Pike", "Mrs Pike"), and family words are not titles ("Father Renn" may be Renn's)
 3) where two entries already share the name under some title, a third form joins neither
 4) a surname is not enough: "Master Renn" is not taken to be "Tobiah Renn"
 5) characters only: "Lady Chapel" and "Chapel" stay two places
 6) a name that is only a title is a name; an entry already under the written slug is used as written
 7) the fold says what it did, and the same fold can use both names
"""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
WORK = Path(tempfile.mkdtemp(prefix="cr-twonames-"))
os.environ["CODERAIN_HOME"] = str(WORK)

from coderain.memory import Entry, Library, split_honorific                  # noqa: E402
from coderain.summarizer import Summarizer                                   # noqa: E402


class _Cfg:
    memory: dict = {}


_n = [0]


def fresh(*titles, rel="characters.md"):
    _n[0] += 1
    lib = Library(WORK / f"lib{_n[0]}")
    store = lib.store(lib.create_story("Two", "A ferry town."))
    for t in titles:
        store.upsert_entry(rel, Entry(title=t, slug=t.lower().replace(" ", "-"), importance=3, body=f"{t} is here."))
    return store, Summarizer(_Cfg(), store, None, None)


def promote(s, title, kind="character", slug=None):
    return s._apply_promotions({"promotions": [{"kind": kind, "slug": slug or title.lower().replace(" ", "-"),
                                                "title": title, "detail": f"{title} did something."}]})


def entries(store, rel="characters.md"):
    return {e.slug: e for e in store.entries(rel)}


def test_split():
    assert split_honorific("Captain Renn") == ("captain", "renn")
    assert split_honorific("the Lady Ashby-Vane") == ("lady", "ashby vane")
    assert split_honorific("Renn") == ("", "renn") and split_honorific("Captain") == ("", "captain")
    assert split_honorific("Father Renn") == ("", "father renn") and split_honorific("Old Tom") == ("", "old tom")


def test_both_ways():
    """1."""
    store, s = fresh("Renn")
    events = promote(s, "Master Renn")
    got = entries(store)
    assert list(got) == ["renn"], list(got)
    assert got["renn"].title == "Renn" and "Master Renn" in got["renn"].aliases, got["renn"].aliases
    assert got["renn"].body.startswith("Master Renn did something."), got["renn"].body
    assert any("Master Renn is renn by another name" in e for e in events), events
    store, s = fresh("Captain Vesper")
    promote(s, "Vesper")
    got = entries(store)
    assert list(got) == ["captain-vesper"] and "Vesper" in got["captain-vesper"].aliases, got
    print("1. a titled and a bare name are one entry, either way round, and the other name is an alias")


def test_two_titles_and_family():
    """2."""
    for first, second in (("Mr Pike", "Mrs Pike"), ("Lord Ashby", "Lady Ashby"), ("Renn", "Father Renn"),
                          ("Renn", "Young Renn"), ("Sister Maud", "Maud")):
        store, s = fresh(first)
        promote(s, second)
        assert len(entries(store)) == 2, (first, second, list(entries(store)))
    print("2. two titled names are two people, and family words are not taken off")


def test_ambiguity_and_surname():
    """3. and 4."""
    store, s = fresh("Renn", "Sir Renn")
    promote(s, "Captain Renn")
    assert sorted(entries(store)) == ["captain-renn", "renn", "sir-renn"], list(entries(store))
    store, s = fresh("Tobiah Renn")
    promote(s, "Master Renn")
    assert sorted(entries(store)) == ["master-renn", "tobiah-renn"], list(entries(store))
    print("3-4. with two of the name on file a third form joins neither, and a surname is not enough")


def test_characters_only_and_edges():
    """5. and 6."""
    store, s = fresh("Chapel", rel="locations.md")
    promote(s, "Lady Chapel", kind="location")
    assert sorted(entries(store, "locations.md")) == ["chapel", "lady-chapel"], list(entries(store, "locations.md"))
    store, s = fresh("Captain")
    promote(s, "Master Captain")
    assert list(entries(store)) == ["captain"], list(entries(store))          # "Captain" is a name here
    store, s = fresh("Renn", "Master Renn")
    promote(s, "Master Renn")
    assert sorted(entries(store)) == ["master-renn", "renn"]
    assert entries(store)["master-renn"].body.startswith("Master Renn did"), "the written slug was not used"
    store, s = fresh("Renn")
    store.upsert_entry("characters.md", Entry(title="Tobiah", slug="master-renn", importance=3, body="Tobiah is here."))
    promote(s, "Master Renn")                                              # the slug names Tobiah's entry: it is used
    got = entries(store)
    assert got["renn"].body == "Renn is here." and got["master-renn"].body.startswith("Master Renn did"), got
    print("5-6. places keep their titles apart; a bare title is a name; a slug on file is used as written")


def test_one_fold_both_names():
    """7."""
    store, s = fresh()
    events = s._apply_promotions({"promotions": [
        {"kind": "character", "slug": "ines-bray", "title": "Ines Bray", "detail": "A ropewalker."},
        {"kind": "character", "slug": "dame-ines-bray", "title": "Dame Ines Bray", "detail": "She was knighted."}]})
    got = entries(store)
    assert list(got) == ["ines-bray"] and "Dame Ines Bray" in got["ines-bray"].aliases, got
    assert sum("by another name" in e for e in events) == 1, events
    print("7. one fold using both names writes one entry, and says so")


for fn in (test_split, test_both_ways, test_two_titles_and_family, test_ambiguity_and_surname,
           test_characters_only_and_edges, test_one_fold_both_names):
    fn()
print("\nTWO NAMES TESTS PASSED")
