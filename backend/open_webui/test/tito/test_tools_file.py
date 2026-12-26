"""``tito.write_tools_file``: a server start never makes the tools file shorter (TQ-9549E5)."""

import json
import os
import stat

import pytest

from open_webui.utils import tito


def tool(name, description='d'):
    return {'name': name, 'description': description, 'input_schema': {}}


ABC = [tool('a'), tool('b'), tool('c')]


@pytest.fixture
def path(tmp_path):
    file = tmp_path / 'tools.json'
    file.write_text(json.dumps(ABC), encoding='utf-8')
    return file


def read(file):
    return json.loads(file.read_text(encoding='utf-8'))


def names(file):
    return [item['name'] for item in read(file)]


def marker_of(file):
    return file.parent / (file.name + '.accept')


def fail_replace(monkeypatch):
    def boom(src, dst):
        raise OSError('replace failed')

    monkeypatch.setattr(tito.os, 'replace', boom)


def test_same_list_is_equal_and_silent(path):
    assert tito.write_tools_file(str(path), ABC) == []
    assert read(path) == ABC


def test_one_more_is_added_silently(path):
    assert tito.write_tools_file(str(path), [*ABC, tool('d')]) == []
    assert names(path) == ['a', 'b', 'c', 'd']


def test_one_less_is_kept_and_named(path):
    messages = tito.write_tools_file(str(path), [tool('a'), tool('c')])
    assert names(path) == ['a', 'c', 'b']
    assert messages == ['lost tools kept in the file: b']


def test_same_count_one_name_swapped_keeps_both(path):
    messages = tito.write_tools_file(str(path), [tool('a'), tool('c'), tool('x')])
    assert names(path) == ['a', 'c', 'x', 'b']
    assert messages == ['lost tools kept in the file: b']


def test_one_lost_and_one_new_keeps_both(path):
    messages = tito.write_tools_file(str(path), [tool('a'), tool('b'), tool('d')])
    assert names(path) == ['a', 'b', 'd', 'c']
    assert messages == ['lost tools kept in the file: c']


def test_two_lost_are_both_kept_and_named(path):
    messages = tito.write_tools_file(str(path), [tool('a')])
    assert names(path) == ['a', 'b', 'c']
    assert messages == ['lost tools kept in the file: b, c']


def test_changed_description_is_written(path):
    payload = [tool('a', 'new text'), tool('b'), tool('c')]
    assert tito.write_tools_file(str(path), payload) == []
    assert read(path) == payload


def test_file_mode_is_kept(path):
    os.chmod(path, 0o640)
    tito.write_tools_file(str(path), ABC)
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o640


def test_owner_of_the_old_file_is_kept(path, monkeypatch):
    calls = []
    monkeypatch.setattr(tito.os, 'fchown', lambda fd, uid, gid: calls.append((uid, gid)))
    info = os.stat(path)
    tito.write_tools_file(str(path), ABC)
    assert calls == [(info.st_uid, info.st_gid)]


def test_owner_that_can_not_be_set_does_not_stop_the_write(path, monkeypatch):
    def denied(fd, uid, gid):
        raise PermissionError('not allowed')

    monkeypatch.setattr(tito.os, 'fchown', denied)
    assert tito.write_tools_file(str(path), [*ABC, tool('d')]) == []
    assert names(path) == ['a', 'b', 'c', 'd']


def test_marker_removes_only_its_names(path):
    marker_of(path).write_text('b\n', encoding='utf-8')
    messages = tito.write_tools_file(str(path), [tool('a')])
    assert names(path) == ['a', 'c']
    assert messages == ['lost tools kept in the file: c', 'removed on purpose: b']
    assert not marker_of(path).exists()


def test_marker_stays_when_replace_raises(path, monkeypatch):
    marker_of(path).write_text('b\n', encoding='utf-8')
    fail_replace(monkeypatch)
    with pytest.raises(OSError):
        tito.write_tools_file(str(path), [tool('a')])
    assert marker_of(path).read_text(encoding='utf-8') == 'b\n'


@pytest.mark.parametrize('content', [None, b'', b'[]'], ids=['missing', 'zero_bytes', 'empty_list'])
def test_missing_or_empty_file_is_written_new(tmp_path, content):
    file = tmp_path / 'tools.json'
    if content is not None:
        file.write_bytes(content)
    messages = tito.write_tools_file(str(file), ABC)
    assert read(file) == ABC
    assert messages == ['tools file was missing or empty, written new: 3 tools: a, b, c']


@pytest.mark.parametrize(
    'content',
    [b'[{"name": "a"', b'["a", "b"]', b'[{"name": "a"}, {"description": "d"}]'],
    ids=['half_json', 'list_of_strings', 'item_without_name'],
)
def test_broken_file_is_not_touched(path, content):
    path.write_bytes(content)
    assert tito.write_tools_file(str(path), ABC) == ['tools file is broken, not touched']
    assert path.read_bytes() == content


def test_replace_error_leaves_old_file_and_no_temp(path, monkeypatch):
    before = path.read_bytes()
    fail_replace(monkeypatch)
    with pytest.raises(OSError):
        tito.write_tools_file(str(path), [tool('a')])
    assert path.read_bytes() == before
    assert os.listdir(path.parent) == [path.name]


def test_symlink_stays_a_symlink(path):
    link = path.parent / 'link.json'
    link.symlink_to(path)
    tito.write_tools_file(str(link), [*ABC, tool('d')])
    assert link.is_symlink()
    assert names(path) == ['a', 'b', 'c', 'd']


def test_vietnamese_text_is_kept_as_utf8(path):
    payload = [*ABC, tool('nhớ', 'Ghi nhớ một điều')]
    tito.write_tools_file(str(path), payload)
    assert read(path) == payload
    assert 'Ghi nhớ một điều'.encode() in path.read_bytes()


def old_write(file, payload, dumps=json.dumps):
    """The three lines main.py had at a4d3130."""
    with open(file, 'w') as fh:
        fh.write(dumps(payload))


def test_old_way_is_bad_one_less_loses_the_tool(path):
    old_write(path, [tool('a'), tool('c')])
    assert names(path) == ['a', 'c']


def test_old_way_is_bad_error_empties_the_file(path):
    def boom(payload):
        raise OSError('stop in the middle')

    with pytest.raises(OSError):
        old_write(path, ABC, dumps=boom)
    assert path.read_bytes() == b''
