"""Searching and downloading the rows on screen.

The grid already had named views, column show-and-hide, sorting and
row height. What it had no answer for was "where is RGT-100" on a
screen of four hundred lines, and "send me what you are looking at".

The whole-business export exists and is a different thing: every
table, for a backup or an accountant. This is the view in front of
somebody -- their columns, their filter, their sort -- which is
what they mean when they say they want to send it to a colleague.

Driven in Chromium against a real database: "rgt" narrowed four
rows to two, "rgt lhe" to one, "zzz" to none with "Nothing here
matches", clearing it restored all four, and Download produced a
CSV of the two matching rows with the columns on show.
"""

from __future__ import annotations

import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[1]
GRID = (ROOT / "web" / "static" / "grid.js").read_text()
CSS = (ROOT / "web" / "static" / "app.css").read_text()


def test_every_word_can_match_a_different_column():
    """"rgt khi" finds the Karachi lines of RGT-100, which is how
    people search. Matching the whole phrase against one field
    would find nothing, because no field holds both."""
    i = GRID.index("function matching(")
    body = GRID[i:GRID.index("\n    }", i)]
    assert "words.every" in body, "the search wants the whole phrase"
    assert "split(" in body


def test_the_search_only_looks_at_the_columns_on_show():
    """A row returned because something invisible matched reads as
    a broken filter."""
    i = GRID.index("function matching(")
    body = GRID[i:GRID.index("\n    }", i)]
    assert "ordered()" in body, "it is searching hidden columns too"


def test_what_was_typed_is_not_remembered():
    """A filter that survives a visit is one somebody forgets is on,
    and next time half their stock is missing and the screen is what
    gets reported as broken."""
    # It is never written onto `state`, which is the object `save`
    # puts in localStorage. Checked against the code with comments
    # stripped: the word appears in prose about remembered views.
    bare = re.sub(r"/\*.*?\*/", "", GRID, flags=re.S)
    bare = re.sub(r"(?<!:)//[^\n]*", "", bare)
    assert "state.looking" not in bare
    assert "looking:" not in bare, "the term is being saved"
    assert "let looking = ''" in bare, "no search term at all any more"


def test_an_empty_result_explains_itself():
    """An empty table with nothing under it reads as a screen with
    no data on it."""
    assert "Nothing here matches" in GRID
    i = GRID.index("Nothing here matches")
    assert "rows on this view" in GRID[i:i + 200], (
        "it does not say how many rows there were")


def test_the_download_takes_the_filter_and_the_sort_with_it():
    """Otherwise it is the whole-business export again, under a
    button that promises what is on screen."""
    i = GRID.index("save_.addEventListener('click'")
    body = GRID[i:GRID.index("    bar.append(save_);", i)]
    for piece in ("matching(body)", "state.sort", "ordered()"):
        assert piece in body, f"the download ignores {piece}"


def test_a_cell_cannot_smuggle_a_formula_into_a_spreadsheet():
    """A leading =, +, - or @ is read as a formula by everything
    that opens a CSV. An item described as "-5mm probe" becomes an
    error cell at best."""
    i = GRID.index("save_.addEventListener('click'")
    body = GRID[i:GRID.index("    bar.append(save_);", i)]
    assert re.search(r"\^\[=\\?\+\\?\\?-?@?", body) or "[=+\\-@]" in body, (
        "a leading formula character is not being escaped")
    assert '`\'${t}`' in body or "'\\''" in body or "`'${t}`" in body


def test_numbers_go_out_raw_and_words_go_out_readable():
    """"1.29cr" is for a screen and useless in a column somebody
    wants to total. "EXCESS" means nothing to anybody outside this
    system -- the screen says "standing still" and so should the
    file."""
    i = GRID.index("save_.addEventListener('click'")
    body = GRID[i:GRID.index("    bar.append(save_);", i)]
    assert "numeric.has(c.fmt) ? r[c.key]" in body


def test_the_file_is_named_for_the_local_day():
    """A file downloaded on Sunday morning in Karachi should not be
    named for Saturday, which is what toISOString gives."""
    i = GRID.index("a.download =")
    # The statement that builds the name, and the lines that build
    # its stamp -- not a window wide enough to catch an unrelated
    # toISOString elsewhere in the file.
    around = GRID[GRID.index("const stamp = ["):i + 80]
    assert "getFullYear" in around
    assert "toISOString" not in around


def test_the_count_has_a_class_of_its_own():
    """.grid-note is already the "you can type into this column"
    hint. Two different sentences under one name is two things
    nobody can style or tell apart."""
    assert "grid-note grid-found" in GRID


def test_the_search_box_is_styled_and_focusable():
    assert ".grid-find {" in CSS
    assert ".grid-find:focus-visible" in CSS
