"""验证静态/动态投影、真实历史引用和不再解析 Kore 的查询加载。"""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from kcirct.trace.kore import KoreReader, bit_vector, history_matches, map_items, metadata_differences
from kcirct.trace.model import Budget, StopCode, TraceError
from kcirct.trace.projection import ProjectionReader, ProjectionWriter, _cell_texts, export_projection

from .test_trace_artifacts import FIXTURE, _bundle, _state_text
from .test_trace_query import execute, small_run


def _fail_parser(*_args: Any, **_kwargs: Any) -> Any:
    """加载投影时任何 KoreParser 调用都视为回归。"""
    raise AssertionError('投影查询不得调用 KoreParser')


def test_projection_retains_memory_types_aliases_and_dynamic_queue(tmp_path: Path) -> None:
    """Bits 宽度、memory 地址和值、全部 aliases 及动态读队列均无损保存。"""
    writer = ProjectionWriter(tmp_path, 'typed-run')
    capture = writer.capture(FIXTURE, state_id='setup', predecessor=None, phase='setup')
    document = json.loads((tmp_path / capture.state.path).read_text())
    assert document['signals']['Demo/%mem'] == {
        'kind': 'memory',
        'entries': [[{'kind': 'bits', 'width': 5, 'value': '2'}, {'kind': 'bits', 'width': 10, 'value': '513'}]],
    }
    assert set(document['signals']['Demo/%r']) == {'kind', 'width', 'value'}
    assert 'cells' not in document and 'nodes' not in document['signals']['Demo/%r']
    reader = ProjectionReader(
        tmp_path / capture.static.path, run_id='typed-run', static_sha256=capture.static.sha256, verify_artifacts=True
    )
    state = reader.read(
        tmp_path / capture.state.path,
        artifact_sha256=capture.state.sha256,
        source_sha256=hashlib.sha256(FIXTURE.read_bytes()).hexdigest(),
        state_id='setup',
        predecessor=None,
    )
    with KoreReader() as original:
        source = original.read(FIXTURE)
    assert metadata_differences(source, state) == ()
    assert state.signals is state.signals
    assert state.history is state.history
    key, value = map_items(state.signals['Demo/%mem'])[0]
    assert (bit_vector(key).width, bit_vector(value).unsigned) == (5, 513)
    assert [(name, signal) for name, signal, _ in state.instances[0].outputs] == [
        ('result', 'Demo/%r'),
        ('mirror', 'Demo/%r'),
    ]
    assert set(state.register_proc) == {'Demo/%read'}
    assert state.uncompressed_sha256 == source.uncompressed_sha256
    assert state.artifact_sha256 != source.artifact_sha256


def test_eval_capture_parses_only_dynamic_cells_and_query_parses_none(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """采集每个 eval、history 引用实际前驱；读取 JSON 时禁用全部 KoreParser。"""
    import pyk.kore.parser

    setup, first, second = (tmp_path / name for name in ('setup.kore', 'first.kore', 'second.kore'))
    setup.write_text(_state_text(0, 0))
    first.write_text(_state_text(1, 0))
    second.write_text(_state_text(2, 1))
    writer = ProjectionWriter(tmp_path, 'eval-run')
    captures = {'setup': writer.capture(setup, state_id='setup', predecessor=None, phase='setup')}
    original_parser = pyk.kore.parser.KoreParser
    calls: list[str] = []

    def only_cells(text: str) -> Any:
        assert "Lbl'-LT-'generatedTop'-GT-'" not in text
        calls.append(text)
        return original_parser(text)

    monkeypatch.setattr(pyk.kore.parser, 'KoreParser', only_cells)
    monkeypatch.setattr(KoreReader, 'read', _fail_parser)
    captures['e0v1'] = writer.capture(first, state_id='e0v1', predecessor='setup', phase='post_eval')
    captures['e0v2'] = writer.capture(second, state_id='e0v2', predecessor='e0v1', phase='post_eval')
    assert calls
    first_doc = json.loads((tmp_path / captures['e0v1'].state.path).read_text())
    assert 'inline' not in first_doc['history']
    assert first_doc['history']['state_id'] == 'setup'
    assert len(list((tmp_path / 'trace-data').glob('static.json'))) == 1
    monkeypatch.setattr(pyk.kore.parser, 'KoreParser', _fail_parser)
    loaded: dict[str, Any] = {}
    predecessors = {'setup': None, 'e0v1': 'setup', 'e0v2': 'e0v1'}

    def load(state_id: str) -> Any:
        if state_id not in loaded:
            item = captures[state_id]
            loaded[state_id] = reader.read(
                tmp_path / item.state.path,
                artifact_sha256=item.state.sha256,
                source_sha256=item.decoded.uncompressed_sha256,
                state_id=state_id,
                predecessor=predecessors[state_id],
            )
        return loaded[state_id]

    static = captures['setup'].static
    reader = ProjectionReader(
        tmp_path / static.path, run_id='eval-run', static_sha256=static.sha256, load_state=load, verify_artifacts=True
    )
    last = load('e0v2')
    assert set(loaded) == {'e0v2'}
    assert bit_vector(last.history['Demo/%r']).unsigned == 1
    assert set(loaded) == {'e0v1', 'e0v2'}
    assert history_matches(load('e0v1'), last)
    assert reader.states_read == 2


def test_capture_rejects_wrong_history_and_changed_static(tmp_path: Path) -> None:
    """不能将不相等的 history 伪装为前驱引用，或悄悄复用变更后的静态结构。"""
    source = tmp_path / 'state.kore'
    source.write_text(_state_text(0, 0))
    writer = ProjectionWriter(tmp_path, 'run')
    writer.capture(source, state_id='setup', predecessor=None, phase='setup')
    source.write_text(_state_text(1, 99))
    with pytest.raises(TraceError) as wrong_history:
        writer.capture(source, state_id='bad', predecessor='setup', phase='post_eval')
    assert wrong_history.value.code == StopCode.INCONSISTENT_EVIDENCE
    source.write_text(_state_text(1, 0).replace('DemoMod', 'ChangedMod'))
    with pytest.raises(TraceError) as changed_static:
        writer.capture(source, state_id='bad-static', predecessor='setup', phase='post_eval')
    assert changed_static.value.code == StopCode.METADATA_CORRUPTION


def test_projection_rejects_wrong_json_identity_and_budget(tmp_path: Path) -> None:
    """源身份与 JSON 身份各自核验；读取预算按实际 JSON 字节收费。"""
    capture = ProjectionWriter(tmp_path, 'run').capture(FIXTURE, state_id='setup', predecessor=None, phase='setup')
    reader = ProjectionReader(
        tmp_path / capture.static.path, run_id='run', static_sha256=capture.static.sha256, verify_artifacts=True
    )
    with pytest.raises(TraceError) as wrong_source:
        reader.read(
            tmp_path / capture.state.path,
            artifact_sha256=capture.state.sha256,
            source_sha256='0' * 64,
            state_id='setup',
            predecessor=None,
        )
    assert wrong_source.value.code == StopCode.HASH_MISMATCH
    with pytest.raises(TraceError) as wrong_artifact:
        reader.read(
            tmp_path / capture.state.path,
            artifact_sha256='0' * 64,
            source_sha256=None,
            state_id='setup',
            predecessor=None,
        )
    assert wrong_artifact.value.code == StopCode.HASH_MISMATCH
    assert reader.read_bytes == capture.static.size_bytes + 2 * capture.state.size_bytes
    with pytest.raises(TraceError) as budget:
        ProjectionReader(
            tmp_path / capture.static.path,
            run_id='run',
            static_sha256=capture.static.sha256,
            budget=Budget(max_state_bytes=10),
        )
    assert budget.value.code == StopCode.STATE_BYTES_BUDGET


def test_cell_extraction_ignores_quoted_labels_and_parentheses() -> None:
    """文本中的伪 cell 标签和转义引号不干扰结构扫描。"""
    text = FIXTURE.read_text()
    assert set(_cell_texts(text)) == set(_cell_texts(text.replace('DemoMod', r'Demo(\\\"quoted)Mod')))


def test_old_import_preserves_state_identity_and_is_readonly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """旧运行转换一次后可删去 Kore 仍加载 JSON；原工件保持不变。"""
    from kcirct.trace.artifacts import RunArtifacts

    original, _, _ = _bundle(tmp_path / 'original')
    before = {path.name: path.read_bytes() for path in original.parent.iterdir()}
    converted = export_projection(original, tmp_path / 'converted')
    assert before == {path.name: path.read_bytes() for path in original.parent.iterdir()}
    monkeypatch.setattr('pyk.kore.parser.KoreParser', _fail_parser)
    monkeypatch.setattr(KoreReader, 'read', _fail_parser)
    with RunArtifacts.open(converted) as run:
        state = run.read_state('e1v1')
        assert run.manifest.run_id == 'run-a'
        assert state.uncompressed_sha256 == run.states['e1v1'].content_sha256
        assert bit_vector(state.history['Demo/%r']).unsigned == 2
        assert bit_vector(run.predecessor('e1v1').signals['Demo/%r']).unsigned == 2


def test_complete_query_graph_is_unchanged_after_projection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """完整 mux 来源图的节点、依赖边和边核验结果与旧状态读取一致。"""
    original = small_run(tmp_path / 'original')
    expected = execute(original)
    converted = export_projection(original, tmp_path / 'converted')
    monkeypatch.setattr('pyk.kore.parser.KoreParser', _fail_parser)
    monkeypatch.setattr(KoreReader, 'read', _fail_parser)
    observed = execute(converted)
    assert observed.status == expected.status
    # 工件证据改指向新 JSON；图身份、值、事实和核验结论必须保持一致。
    assert tuple(replace(node, evidence=()) for node in observed.nodes) == tuple(
        replace(node, evidence=()) for node in expected.nodes
    )
    assert tuple(replace(edge, evidence=()) for edge in observed.edges) == tuple(
        replace(edge, evidence=()) for edge in expected.edges
    )
    assert observed.frontier == expected.frontier


def test_import_keeps_missing_predecessor_as_gap(tmp_path: Path) -> None:
    """当前状态可导出，但缺失前驱不能由相邻 dump 或时间伪造。"""
    from kcirct.trace.artifacts import RunArtifacts

    original, _, _ = _bundle(tmp_path / 'original')
    (original.parent / 'state-2.kore.gz').unlink()
    converted = export_projection(original, tmp_path / 'converted')
    with RunArtifacts.open(converted) as run:
        state = run.read_state('e1v1')
        assert bit_vector(state.history['Demo/%r']).unsigned == 2
        assert run.states['e0v2'].retention == 'missing'
        with pytest.raises(TraceError) as gap:
            run.predecessor('e1v1')
        assert gap.value.code == StopCode.HISTORY_GAP


def test_memory_history_query_is_unchanged_without_kore(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """多次同址写入及跨求值历史仍逐边核验，JSON 路径不裁剪旧值链。"""
    from .test_trace_memory import Snapshot
    from .test_trace_memory import execute as execute_memory
    from .test_trace_memory import memory_run

    original = memory_run(
        tmp_path / 'original',
        [
            Snapshot(memory={2: 7}, clock=1, address=2, data=7),
            Snapshot(memory={2: 7}),
            Snapshot(memory={2: 11}, clock=1, address=2, data=11),
        ],
    )
    expected = execute_memory(original, 3)
    converted = export_projection(original, tmp_path / 'converted')
    monkeypatch.setattr('pyk.kore.parser.KoreParser', _fail_parser)
    monkeypatch.setattr(KoreReader, 'read', _fail_parser)
    observed = execute_memory(converted, 3)
    assert observed.status == expected.status
    assert observed.status.query == 'complete'
    assert tuple(replace(node, evidence=()) for node in observed.nodes) == tuple(
        replace(node, evidence=()) for node in expected.nodes
    )
    assert tuple(replace(edge, evidence=()) for edge in observed.edges) == tuple(
        replace(edge, evidence=()) for edge in expected.edges
    )
    assert observed.scope['audit']['history_edges'] == expected.scope['audit']['history_edges']


def test_static_decode_failure_charges_consumed_json_bytes(tmp_path: Path) -> None:
    """静态 JSON 已读完后的结构预算失败也必须计入失败动作的实际读取量。"""
    capture = ProjectionWriter(tmp_path, 'run').capture(FIXTURE, state_id='setup', predecessor=None, phase='setup')
    with pytest.raises(TraceError) as caught:
        ProjectionReader(
            tmp_path / capture.static.path,
            run_id='run',
            static_sha256=capture.static.sha256,
            budget=Budget(max_ast_nodes=1),
        )
    assert caught.value.code == StopCode.AST_NODES_BUDGET
    assert caught.value.details['read_bytes'] == capture.static.size_bytes


@pytest.mark.parametrize('stage', ['static', 'state'])
def test_projection_checks_deadline_after_decoding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str) -> None:
    """模拟解码跨过截止时间，无需真实等待；读取完成不等于整个状态解码完成。"""
    import kcirct.trace.projection as projection

    capture = ProjectionWriter(tmp_path, 'run').capture(FIXTURE, state_id='setup', predecessor=None, phase='setup')
    clock = [0.0]
    monkeypatch.setattr(projection, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
    original_unpack, original_view = projection._term_unpack, projection._state_view

    def slow_unpack(*args: Any, **kwargs: Any) -> Any:
        result = original_unpack(*args, **kwargs)
        clock[0] = 2.0
        return result

    def slow_view(*args: Any, **kwargs: Any) -> Any:
        result = original_view(*args, **kwargs)
        clock[0] = 2.0
        return result

    if stage == 'static':
        monkeypatch.setattr(projection, '_term_unpack', slow_unpack)
        with pytest.raises(TraceError) as caught:
            ProjectionReader(
                tmp_path / capture.static.path,
                run_id='run',
                static_sha256=capture.static.sha256,
                budget=Budget(max_seconds=1),
            )
        assert caught.value.code == StopCode.TIME_BUDGET
        assert caught.value.details['read_bytes'] == capture.static.size_bytes
    else:
        reader = ProjectionReader(
            tmp_path / capture.static.path,
            run_id='run',
            static_sha256=capture.static.sha256,
            budget=Budget(max_seconds=1),
        )
        monkeypatch.setattr(projection, '_state_view', slow_view)
        with pytest.raises(TraceError) as caught:
            reader.read(
                tmp_path / capture.state.path,
                artifact_sha256=capture.state.sha256,
                source_sha256=capture.decoded.uncompressed_sha256,
                state_id='setup',
                predecessor=None,
            )
        assert caught.value.code == StopCode.TIME_BUDGET
        assert reader.read_bytes == capture.static.size_bytes + capture.state.size_bytes
        assert reader.states_read == 1
