"""真实仿真的默认 JSON 投影保持双求值状态链、波形与 KORE 依赖语义。"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from vcdvcd import VCDVCD

from kcirct._simulate import simulate
from kcirct.trace import TraceRun
from kcirct.trace.model import Observation, QueryRequest, Target

if TYPE_CHECKING:
    from kcirct.trace.model import TraceReport

_RESOURCE = Path(__file__).parents[1] / 'resources/trace/simulation'


def _runtime() -> tuple[Path, Path]:
    """仅在调用者指定真实编译定义与 parser 时运行，跳过不算验收通过。"""
    definition = os.getenv('KCIRCT_TRACE_DEFINITION_DIR')
    parser = os.getenv('KCIRCT_TRACE_PARSER')
    if definition is None or parser is None:
        pytest.skip('真实投影仿真需要显式 KCIRCT_TRACE_DEFINITION_DIR 和 KCIRCT_TRACE_PARSER')
    return Path(definition), Path(parser)


def _without_run_identity(value: Any) -> Any:
    """只消除两个独立运行的 ID，保留数据值、选择、求值位置及所有依赖事实。"""
    if isinstance(value, dict):
        return {key: _without_run_identity(item) for key, item in value.items() if key != 'run_id'}
    if isinstance(value, list):
        return [_without_run_identity(item) for item in value]
    return value


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def _semantic_graph(report: TraceReport) -> tuple[list[str], list[str]]:
    """按执行坐标对齐跨运行节点；比较全部依赖与候选边，不比较工件路径和运行 UUID。"""
    coordinates = {node.id: _canonical(_without_run_identity(node.ref.to_dict())) for node in report.nodes}
    assert len(set(coordinates.values())) == len(coordinates)
    nodes = [
        _canonical(
            _without_run_identity(
                {
                    'ref': node.ref.to_dict(),
                    'value': node.value.to_dict() if node.value is not None else None,
                    'type': node.type,
                    'operation_name': node.operation_name,
                    'attributes': node.attributes,
                    'observation': node.observation.to_dict() if node.observation is not None else None,
                    'facts': node.facts,
                }
            )
        )
        for node in report.nodes
    ]
    edges = [
        _canonical(
            {
                'source': coordinates[edge.source],
                'target': coordinates[edge.target],
                'kind': edge.kind,
                'label': edge.label,
            }
        )
        for edge in report.edges
    ]
    return sorted(nodes), sorted(edges)


def _assert_observed_capture(report: TraceReport, expected: dict[str, Any]) -> None:
    """检查输出与实际可达的首轮捕获，防止第二次求值或相同时间标签覆盖来源。"""
    assert report.status.query == 'complete'
    assert not report.frontier
    by_id = {node.id: node for node in report.nodes}
    root = by_id[report.scope['root_node']]
    assert root.observation is not None
    assert root.observation.event_index == expected['observation']['event_index']
    assert root.observation.evaluation == expected['observation']['evaluation']
    assert root.value is not None
    assert (root.value.unsigned, root.value.width) == (expected['value']['value'], expected['value']['width'])

    visited = {root.id}
    pending = [root.id]
    while pending:
        target = pending.pop()
        for edge in report.edges:
            if edge.target == target and edge.kind in ('alias', 'data', 'capture', 'prior_state'):
                if edge.source not in visited:
                    visited.add(edge.source)
                    pending.append(edge.source)
    commits = [
        node
        for node in report.nodes
        if node.id in visited
        and node.ref.state_id == expected['commit']['state_id']
        and node.ref.view == 'committed'
        and node.facts.get('decision') == expected['commit']['decision']
    ]
    assert len(commits) == 1
    assert commits[0].facts['old']['value'] == str(expected['commit']['old'])
    assert commits[0].facts['next']['value'] == str(expected['commit']['next'])
    assert any(edge.kind == 'capture' and edge.target == commits[0].id for edge in report.edges)
    assert {'capture', 'control', 'prior_state'} <= {edge.kind for edge in report.edges}


def test_default_projection_without_kore_history_matches_real_kore_trace(tmp_path: Path) -> None:
    """默认 JSON 无 keep_states 仍能查询；两种文件策略与显式核验不改变实际捕获图。"""
    definition, parser = _runtime()
    expected = json.loads((_RESOURCE / 'expected.json').read_text())
    query = QueryRequest(Target('signal', name=expected['target']), Observation('dump', event_index=4))
    paths: dict[str, Path] = {}
    graphs = []
    for mode in ('json', 'kore'):
        directory = tmp_path / mode
        work = directory / 'run'
        options: dict[str, Any] = {} if mode == 'json' else {'trace_format': 'kore', 'keep_states': True}
        result = simulate(
            _RESOURCE / 'design.generic.mlir',
            top_module='TraceSimulation',
            inputs_file=_RESOURCE / 'inputs.json',
            output=directory / 'trace.vcd',
            work_dir=work,
            definition_dir=definition,
            parser=parser,
            **options,
        )
        assert result['status'] == 'pass', result
        assert result['events_completed'] == 5
        assert result['simulation_calls'] == 10
        paths[mode] = directory / 'trace.vcd'

        manifest = json.loads((work / 'trace-run.json').read_text())
        entries = [json.loads(line) for line in (work / 'trace-states.jsonl').read_text().splitlines()]
        evaluations = [entry for entry in entries if entry.get('phase') == 'post_eval']
        dumps = [entry for entry in entries if entry.get('phase') == 'dump']
        setup = [entry for entry in entries if entry.get('phase') == 'setup']
        assert len(setup) == 1
        assert [(entry['event_index'], entry['evaluation']) for entry in evaluations] == [
            (event, evaluation) for event in range(5) for evaluation in (1, 2)
        ]
        assert [(entry['event_index'], entry['evaluation']) for entry in dumps] == [(event, 2) for event in range(5)]
        predecessor = setup[0]['state_id']
        for entry in evaluations:
            assert entry['retention'] == 'retained'
            assert entry['completion']['status'] == 'completed'
            assert entry['predecessor'] == predecessor
            predecessor = entry['state_id']
        if mode == 'json':
            assert not list((work / 'states').glob('*.kore.gz'))
            assert 'trace_projection_static' in manifest['artifacts']
            assert all(manifest['artifacts'][entry['artifact']]['role'] == 'projection_state' for entry in evaluations)
        else:
            assert len(list((work / 'states').glob('*.kore.gz'))) == 10
            assert all(manifest['artifacts'][entry['artifact']]['role'] == 'state' for entry in evaluations)

        for verify in (False, True):
            report = TraceRun.open(work / 'trace-run.json', verify_artifacts=verify).query(query)
            _assert_observed_capture(report, expected)
            graphs.append(_semantic_graph(report))

    assert all(graph == graphs[0] for graph in graphs[1:])
    projected_vcd = VCDVCD(str(paths['json']))
    legacy_vcd = VCDVCD(str(paths['kore']))
    assert set(projected_vcd.signals) == set(legacy_vcd.signals)
    assert projected_vcd.timescale == legacy_vcd.timescale
    for signal in projected_vcd.signals:
        assert projected_vcd[signal].size == legacy_vcd[signal].size
        assert projected_vcd[signal].tv == legacy_vcd[signal].tv
