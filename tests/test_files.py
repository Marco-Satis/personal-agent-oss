"""File management core (MB627 D0/D1a): root checks, path escapes, deny list, names, limits.

Everything happens below tmp_path with invented names (Mia, Ben); no real user data.
"""

import os
import unicodedata

import pytest

from personal_agent import files
from personal_agent.approval import PROTECTED_PARTS
from personal_agent.files import (
    InvalidName, LimitError, NotFound, RootError, StaleError,
    check_name, info, is_locked_name, list_dir, read_file, register_root, safe_parts, setup_root_dir,
)
from personal_agent.modules import by_name, parse_modules

KEY = b"k" * 32


@pytest.fixture
def home(tmp_path):
    h = tmp_path / "home"
    h.mkdir()
    return h


@pytest.fixture
def root(home):
    path = setup_root_dir(home)
    return register_root(path, home=home)


def put(root, rel, data=b"x"):
    path = os.path.join(root.path, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data)
    return path


def names(page):
    return [e.name for e in page.entries]


# --- D0: module and root folder -------------------------------------------------------------


def test_module_files_is_off_by_default():
    assert by_name("files") is not None
    assert "files" not in parse_modules(None)
    assert "files" in parse_modules("files")
    assert "files" in parse_modules("all")


def test_constants():
    assert files.ROOT_NAME == "Nightporch-Dateien"
    assert files.MAX_ROOTS == 1


def test_import_creates_nothing(home):
    assert os.listdir(home) == []


def test_setup_creates_the_folder_once_with_0750(home):
    path = setup_root_dir(home)
    assert path == home / "Nightporch-Dateien"
    mask = os.umask(0)
    os.umask(mask)
    assert (path.stat().st_mode & 0o777) == 0o750 & ~mask
    assert setup_root_dir(home) == path  # idempotent


def test_setup_refuses_symlink_and_file(home, tmp_path):
    (home / "Nightporch-Dateien").symlink_to(tmp_path)
    with pytest.raises(RootError):
        setup_root_dir(home)


def test_setup_refuses_a_file(home):
    (home / "Nightporch-Dateien").write_text("x")
    with pytest.raises(RootError):
        setup_root_dir(home)


# --- root registration ---------------------------------------------------------------------


def test_register_ok(root, home):
    assert root.path == str(home / "Nightporch-Dateien")
    assert root.dev and root.ino


def test_second_root_is_refused(root, home):
    other = home / "Zweiter"
    other.mkdir()
    with pytest.raises(RootError, match="only one"):
        register_root(other, home=home, existing=[root])


@pytest.mark.parametrize("candidate", ["/", "/etc", "/proc", "/dev", "/var/lib", "/usr/lib", "/root"])
def test_system_folders_are_refused(candidate, home):
    with pytest.raises(RootError):
        register_root(candidate, home=home)


def test_root_outside_home_is_refused(tmp_path, home):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    with pytest.raises(RootError, match="below the home"):
        register_root(outside, home=home)


def test_home_itself_and_parent_are_refused(home, tmp_path):
    with pytest.raises(RootError):
        register_root(home, home=home)
    with pytest.raises(RootError):
        register_root(tmp_path, home=home)


def test_missing_and_file_roots_are_refused(home):
    with pytest.raises(RootError):
        register_root(home / "nope", home=home)
    f = home / "datei.txt"
    f.write_text("x")
    with pytest.raises(RootError, match="not a directory"):
        register_root(f, home=home)


def test_symlink_root_and_symlink_parent_are_refused(home, tmp_path):
    real = home / "Echt"
    real.mkdir()
    (home / "Link").symlink_to(real)
    with pytest.raises(RootError, match="symlink"):
        register_root(home / "Link", home=home)
    (real / "Sub").mkdir()
    with pytest.raises(RootError, match="symlink"):
        register_root(home / "Link" / "Sub", home=home)


@pytest.mark.parametrize("secret", [".ssh", ".claude", ".aws", ".gnupg", ".config"])
def test_secrets_folders_cannot_be_a_root(home, secret):
    d = home / secret
    d.mkdir()
    with pytest.raises(RootError):
        register_root(d, home=home)


def test_protected_state_folder_cannot_be_a_root_or_contain_one(home):
    state = home / "state"
    state.mkdir()
    with pytest.raises(RootError, match="protected"):
        register_root(state, home=home, protected=[state])
    inner = state / "inner"
    inner.mkdir()
    with pytest.raises(RootError, match="protected"):
        register_root(inner, home=home, protected=[state])


def test_root_containing_a_protected_folder_is_refused(home):
    outer = home / "Alles"
    (outer / "state").mkdir(parents=True)
    with pytest.raises(RootError, match="protected"):
        register_root(outer, home=home, protected=[outer / "state"])


def test_root_containing_a_locked_place_is_refused(home):
    outer = home / "Fotos"
    (outer / "Mia" / ".ssh").mkdir(parents=True)
    with pytest.raises(RootError, match="locked"):
        register_root(outer, home=home)
    other = home / "Docs"
    other.mkdir()
    (other / "backup.kdbx").write_bytes(b"x")
    with pytest.raises(RootError, match="locked"):
        register_root(other, home=home)


def test_app_dir_at_top_level_is_tolerated(home):
    d = home / "Nightporch-Dateien"
    (d / ".nightporch" / "trash").mkdir(parents=True)
    assert register_root(d, home=home)


def test_root_identity_is_checked_on_every_open(root, home):
    fd = files.open_root(root)
    os.close(fd)
    path = home / "Nightporch-Dateien"
    path.rename(home / "alt")
    path.mkdir()
    with pytest.raises(RootError, match="changed"):
        files.open_root(root)
    with pytest.raises(RootError):
        list_dir(root, "", KEY)


# --- path escapes --------------------------------------------------------------------------


@pytest.mark.parametrize("rel", [
    "..", "../x", "a/../../x", "/etc/passwd", "//etc", "a//b", "a/./b", "a\\b", "a/b\x00c", "a/\n",
    "x/" + "d/" * 13 + "f", "a" * 5000, ".hidden", "ok/.hidden", "..%2f..", "%2e%2e/%2e%2e",
])
def test_unsafe_relative_paths(root, rel):
    # percent signs are ordinary characters: "..%2f.." is just an absent name, not an escape
    with pytest.raises(NotFound):
        info(root, rel, KEY)


def test_dot_is_the_root():
    assert safe_parts(".") == () and safe_parts("") == ()


def test_parts_as_sequence_are_checked_too(root):
    with pytest.raises(NotFound):
        safe_parts(["a", ".."])
    with pytest.raises(NotFound):
        safe_parts(["a/b"])
    assert safe_parts(["a", "b"]) == ("a", "b")


def test_symlink_file_out_of_the_root_is_not_found(root, tmp_path):
    secret = tmp_path / "outside.txt"
    secret.write_text("geheim")
    os.symlink(secret, os.path.join(root.path, "link.txt"))
    assert "link.txt" not in names(list_dir(root, "", KEY))
    with pytest.raises(NotFound):
        info(root, "link.txt", KEY)
    with pytest.raises(NotFound):
        read_file(root, "link.txt", KEY, 1000)


def test_symlink_dir_out_of_the_root_is_not_found(root, tmp_path):
    outside = tmp_path / "fremd"
    outside.mkdir()
    (outside / "a.txt").write_text("a")
    os.symlink(outside, os.path.join(root.path, "Ordner"))
    assert names(list_dir(root, "", KEY)) == []
    with pytest.raises(NotFound):
        list_dir(root, "Ordner", KEY)
    with pytest.raises(NotFound):
        read_file(root, "Ordner/a.txt", KEY, 100)


def test_symlink_in_the_middle_of_a_path(root, tmp_path):
    put(root, "echt/a.txt", b"a")
    os.symlink(os.path.join(root.path, "echt"), os.path.join(root.path, "kurz"))
    with pytest.raises(NotFound):
        read_file(root, "kurz/a.txt", KEY, 100)


def test_hardlink_to_an_outside_file_is_not_found(root, tmp_path):
    secret = tmp_path / "outside.txt"
    secret.write_text("geheim")
    os.link(secret, os.path.join(root.path, "hart.txt"))
    assert "hart.txt" not in names(list_dir(root, "", KEY))
    with pytest.raises(NotFound):
        read_file(root, "hart.txt", KEY, 100)
    with pytest.raises(NotFound):
        info(root, "hart.txt", KEY)


def test_fifo_is_ignored_and_does_not_hang(root):
    os.mkfifo(os.path.join(root.path, "pipe"))
    assert names(list_dir(root, "", KEY)) == []
    with pytest.raises(NotFound):
        read_file(root, "pipe", KEY, 100)


def test_other_device_is_not_followed(root, monkeypatch):
    put(root, "Ordner/a.txt", b"a")
    real = os.fstat

    def fake(fd):
        st = real(fd)
        return os.stat_result((st.st_mode, st.st_ino, st.st_dev + 1) + tuple(st)[3:]) if os.path.isdir(f"/proc/self/fd/{fd}") \
            and os.readlink(f"/proc/self/fd/{fd}").endswith("Ordner") else st

    monkeypatch.setattr(files.os, "fstat", fake)
    with pytest.raises(NotFound):
        list_dir(root, "Ordner", KEY)


def test_race_directory_swapped_for_a_symlink_after_listing(root, tmp_path):
    put(root, "Ordner/a.txt", b"a")
    outside = tmp_path / "fremd"
    outside.mkdir()
    (outside / "a.txt").write_text("fremd")
    entry = list_dir(root, "", KEY).entries[0]
    assert entry.name == "Ordner"
    swapped = []

    def hook(stage, name):
        if stage == "dir" and not swapped:
            swapped.append(1)
            os.rename(os.path.join(root.path, "Ordner"), os.path.join(root.path, "Ordner.alt"))
            os.symlink(outside, os.path.join(root.path, "Ordner"))

    files._race_hook = hook
    try:
        with pytest.raises(NotFound):
            read_file(root, "Ordner/a.txt", KEY, 100)
    finally:
        files._race_hook = None
    assert swapped


def test_race_file_swapped_for_a_symlink_before_open(root, tmp_path):
    put(root, "a.txt", b"a")
    outside = tmp_path / "fremd.txt"
    outside.write_text("fremd")

    def hook(stage, name):
        if stage == "open" and name == "a.txt":
            os.unlink(os.path.join(root.path, "a.txt"))
            os.symlink(outside, os.path.join(root.path, "a.txt"))

    files._race_hook = hook
    try:
        with pytest.raises(NotFound):
            read_file(root, "a.txt", KEY, 100)
    finally:
        files._race_hook = None


def test_race_file_replaced_by_a_hardlink_before_open(root, tmp_path):
    put(root, "a.txt", b"a")
    outside = tmp_path / "fremd.txt"
    outside.write_text("fremd")

    def hook(stage, name):
        if stage == "open":
            os.unlink(os.path.join(root.path, "a.txt"))
            os.link(outside, os.path.join(root.path, "a.txt"))

    files._race_hook = hook
    try:
        with pytest.raises(NotFound):
            read_file(root, "a.txt", KEY, 100)
    finally:
        files._race_hook = None


# --- deny list -----------------------------------------------------------------------------


LOCKED = [
    ".ssh", ".gnupg", ".aws", ".kube", ".docker", ".claude", ".config", ".git", "secrets", ".nightporch",
    ".env", ".env.local", "prod.env", ".envrc", ".netrc", ".pgpass", ".npmrc", ".pypirc", "credentials.json",
    "credentials", "id_rsa", "id_rsa.pub", "id_ed25519", "id_ecdsa", "a.pem", "b.key", "c.p12", "d.pfx",
    "tresor.kdbx", "alt.kdb", "x.keyx", "y.asc", "z.gpg", "known_hosts", "authorized_keys", "shadow", "passwd",
    "konten.sqlite", "users.json", "audit.jsonl", ".mcp.json", ".claude.json", ".vscode", ".idea",
]


@pytest.mark.parametrize("name", LOCKED)
def test_locked_names_are_locked_in_every_spelling(name):
    assert is_locked_name(name)
    assert is_locked_name(name.upper())
    assert is_locked_name(name.capitalize())


def test_deny_list_covers_the_protected_parts_of_the_approval_broker():
    for part in PROTECTED_PARTS:
        assert is_locked_name(part), part


def test_look_alike_spellings_are_locked():
    assert is_locked_name("ＩＤ_ＲＳＡ")  # full-width ID_RSA
    assert is_locked_name(unicodedata.normalize("NFD", "Credentials"))


def test_ordinary_names_are_not_locked():
    for name in ("Urlaub.jpg", "notiz.md", "Rechnung Mia.pdf", "keyboard.txt", "environment.txt"):
        assert not is_locked_name(name)


def test_locked_entries_are_invisible_everywhere(root):
    for name in ("id_rsa", "a.pem", ".env", "tresor.kdbx", "konten.sqlite"):
        put(root, name)
    put(root, "Ordner/b.key")
    put(root, "Ordner/ok.txt")
    os.makedirs(os.path.join(root.path, ".ssh"))
    put(root, ".ssh/config")
    put(root, ".git/config")
    put(root, ".nightporch/journal.jsonl")
    assert names(list_dir(root, "", KEY)) == ["Ordner"]
    assert names(list_dir(root, "Ordner", KEY)) == ["ok.txt"]


@pytest.mark.parametrize("rel", ["id_rsa", "a.pem", ".ssh", ".ssh/config", "Ordner/b.key", ".git/config",
                                 ".nightporch/journal.jsonl", "ID_RSA", "Ordner/.hidden"])
def test_locked_entries_are_not_found_with_the_same_answer_as_missing(root, rel):
    put(root, "Ordner/b.key")
    put(root, "Ordner/.hidden")
    put(root, "id_rsa")
    put(root, "a.pem")
    put(root, ".ssh/config")
    put(root, ".git/config")
    put(root, ".nightporch/journal.jsonl")
    for call in (lambda: info(root, rel, KEY), lambda: read_file(root, rel, KEY, 100), lambda: list_dir(root, rel, KEY)):
        with pytest.raises(NotFound) as locked:
            call()
        assert str(locked.value) == ""
    with pytest.raises(NotFound) as missing:
        info(root, "gibt/es/nicht", KEY)
    assert type(missing.value) is NotFound and str(missing.value) == ""


def test_hidden_dot_entries_are_hidden(root):
    put(root, ".versteckt.txt")
    put(root, "sichtbar.txt")
    assert names(list_dir(root, "", KEY)) == ["sichtbar.txt"]


# --- names ---------------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["Urlaub 2026.jpg", "Mia & Ben.txt", "ä-ö-ü.md", "日本語.txt", "emoji 😀.png",
                                  "a.b.c", "x" * 255, "ä" * 127, "-nicht.txt"[1:]])
def test_valid_names(name):
    assert check_name(name) == unicodedata.normalize("NFC", name)


@pytest.mark.parametrize("name", [
    "", ".", "..", ".versteckt", "-rf", " voran", "hinten ", "hinten.", "a/b", "a\\b", "a\x00b", "a\nb", "a\tb",
    "a‮b", "a​b", "a⁦b", "a﻿b", "a\U000e0041b", "x" * 256, "ä" * 128, "...", "   ",
    "CON", "con.txt", "Nul", "COM1", "lpt9.log", "Aux.tar.gz", "id_rsa", "x.pem", ".env", "tresor.kdbx",
    ".nightporch", "secrets",
])
def test_invalid_names_are_rejected_not_repaired(name):
    with pytest.raises(InvalidName):
        check_name(name)


def test_non_string_name():
    with pytest.raises(InvalidName):
        check_name(None)  # type: ignore[arg-type]


def test_nfc_is_the_only_normalisation():
    decomposed = unicodedata.normalize("NFD", "Märchen.txt")
    assert decomposed != "Märchen.txt"
    assert check_name(decomposed) == "Märchen.txt"


def test_name_length_counts_bytes_not_characters():
    check_name("ä" * 127 + "a")  # 255 bytes
    with pytest.raises(InvalidName):
        check_name("ä" * 127 + "ab")  # 256 bytes


def test_collisions_up_to_case_and_unicode_variant():
    assert files.name_collides("Märchen.TXT", [unicodedata.normalize("NFD", "märchen.txt")])
    assert files.name_collides("A.txt", ["a.TXT"])
    assert not files.name_collides("a.txt", ["b.txt"])


def test_show_name_makes_special_characters_visible():
    assert files.show_name("a‮b") == "a\\u{202e}b"
    assert files.show_name("a\nb") == "a\\u{a}b"
    assert files.show_name("normal ä") == "normal ä"


# --- listing and info ----------------------------------------------------------------------


def test_list_sorts_folders_first_and_gives_metadata(root):
    put(root, "b.txt", b"12345")
    put(root, "A.txt", b"1")
    put(root, "Ordner/x.txt")
    page = list_dir(root, "", KEY)
    assert names(page) == ["Ordner", "A.txt", "b.txt"]
    assert [e.kind for e in page.entries] == ["dir", "file", "file"]
    assert page.entries[2].size == 5 and page.entries[0].size == 0
    assert page.total == 3 and not page.truncated and page.next_offset is None


def test_list_unreadable_names_are_skipped(root):
    put(root, "ok.txt")
    try:
        put(root, "bad‮name.txt")
    except OSError:
        pytest.skip("file system refuses the name")
    assert names(list_dir(root, "", KEY)) == ["ok.txt"]


def test_public_view_has_no_path_and_no_inode(root):
    put(root, "Ordner/x.txt", b"abc")
    entry = list_dir(root, "Ordner", KEY).entries[0]
    pub = entry.public()
    assert set(pub) == {"id", "name", "kind", "size", "mtime", "etag"}
    assert root.path not in repr(entry) and "Ordner" not in repr(entry)
    assert pub["id"].startswith("f_") and len(pub["id"]) == 18


def test_ids_are_stable_per_key_and_differ_between_keys(root):
    put(root, "a.txt")
    a = list_dir(root, "", KEY).entries[0].id
    assert a == list_dir(root, "", KEY).entries[0].id == info(root, "a.txt", KEY).id
    assert a != list_dir(root, "", b"z" * 32).entries[0].id


def test_etag_changes_with_content(root):
    path = put(root, "a.txt", b"eins")
    first = info(root, "a.txt", KEY).etag
    with open(path, "wb") as fh:
        fh.write(b"zwei drei")
    os.utime(path, (1, 1))
    assert info(root, "a.txt", KEY).etag != first


def test_paging_and_directory_cap(root, monkeypatch):
    for i in range(7):
        put(root, f"f{i}.txt")
    page = list_dir(root, "", KEY, limit=3)
    assert names(page) == ["f0.txt", "f1.txt", "f2.txt"] and page.next_offset == 3
    page = list_dir(root, "", KEY, limit=3, offset=6)
    assert names(page) == ["f6.txt"] and page.next_offset is None
    assert len(list_dir(root, "", KEY, limit=10_000).entries) == 7  # never above PAGE_ENTRIES
    monkeypatch.setattr(files, "MAX_DIR_ENTRIES", 4)
    capped = list_dir(root, "", KEY)
    assert capped.truncated and len(capped.entries) <= 4


def test_page_limit_is_the_ceiling(root):
    assert files.PAGE_ENTRIES == 200 and files.MAX_DIR_ENTRIES == 5000


def test_info_of_root_and_depth_limit(root):
    entry = info(root, "", KEY)
    assert entry.kind == "dir" and entry.name == files.ROOT_NAME
    path = "/".join(["d"] * files.MAX_DEPTH)
    put(root, path + "/f.txt")
    # one level deeper than allowed
    with pytest.raises(NotFound):
        info(root, path + "/f.txt", KEY)
    assert info(root, "/".join(["d"] * (files.MAX_DEPTH - 1)), KEY).kind == "dir"


# --- reading and limits --------------------------------------------------------------------


def test_read_file_content_and_etag(root):
    put(root, "a.txt", b"Hallo Mia")
    data, entry = read_file(root, "a.txt", KEY, 100)
    assert data == b"Hallo Mia" and entry.size == 9
    assert read_file(root, "a.txt", KEY, 100, expect_etag=entry.etag)[0] == data
    with pytest.raises(StaleError):
        read_file(root, "a.txt", KEY, 100, expect_etag="0" * 16)


def test_read_file_size_cap(root):
    put(root, "gross.bin", b"x" * 101)
    with pytest.raises(LimitError):
        read_file(root, "gross.bin", KEY, 100)
    assert len(read_file(root, "gross.bin", KEY, 101)[0]) == 101


def test_read_cap_has_an_absolute_ceiling(root, monkeypatch):
    monkeypatch.setattr(files, "MAX_READ_BYTES", 10)
    put(root, "a.bin", b"x" * 11)
    with pytest.raises(LimitError):
        read_file(root, "a.bin", KEY, 10**9)


def test_read_of_a_directory_or_root_is_not_found(root):
    put(root, "Ordner/a.txt")
    with pytest.raises(NotFound):
        read_file(root, "Ordner", KEY, 100)
    with pytest.raises(NotFound):
        read_file(root, "", KEY, 100)


def test_file_that_grows_while_reading_is_cut_off(root, monkeypatch):
    path = put(root, "a.bin", b"x" * 50)
    real_read = os.read
    state = {"n": 0}

    def growing(fd, n):
        state["n"] += 1
        if state["n"] == 1:
            with open(path, "ab") as fh:
                fh.write(b"y" * 200)
        return real_read(fd, n)

    monkeypatch.setattr(files.os, "read", growing)
    with pytest.raises(LimitError):
        read_file(root, "a.bin", KEY, 100)


# --- isolation of the core -----------------------------------------------------------------


def test_core_imports_nothing_from_web_bridge_or_network():
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(files))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            imported.add((node.module or "") if node.level == 0 else "." * node.level + (node.module or ""))
        elif isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
    flat = " ".join(sorted(imported))
    for banned in ("web", "bridge", "socket", "http", "urllib", "requests", "ssl", "subprocess", "sqlite3"):
        assert banned not in flat.replace("textsafe", ""), banned


def test_files_cannot_create_anything_outside_the_root(root, home):
    before = sorted(os.listdir(home))
    list_dir(root, "", KEY)
    with pytest.raises(NotFound):
        info(root, "../x", KEY)
    assert sorted(os.listdir(home)) == before
