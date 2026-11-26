"""内容复验为可选成本；普通文件更新与算法一致性仍有明确行为。"""

from __future__ import annotations

from collections import Counter
from pathlib import Path

import pytest

from kcirct.trace.artifacts import RunArtifacts
from kcirct.trace.kore import bit_vector
from kcirct.trace.model import Budget, StopCode, TraceError
from kcirct.trace.projection import export_projection

from .test_trace_artifacts import _bundle, _state_text


def test_default_does_not_scan_artifact_hashes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """默认路径读取并检查实际状态，但不反复计算文件内容摘要。"""
    path, _, _ = _bundle(tmp_path / 'run')

    def unexpected_hash(_run: RunArtifacts, _path: Path) -> str:
        raise AssertionError('默认模式不应扫描工件摘要')

    monkeypatch.setattr(RunArtifacts, '_hash', unexpected_hash)
    with RunArtifacts.open(path) as run:
        for _ in range(3):
            assert bit_vector(run.read_state('e1v1').signals['Demo/%r']).unsigned == 3
            run.predecessor('e1v1')
        assert run.audit['artifact_verification'] == 'none'
        assert run.audit['artifacts'] == {}
        assert run.audit['accessed_artifacts']


def test_opt_in_hashes_each_unchanged_artifact_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """显式复验按唯一工件执行，重复节点访问不重复扫描 manifest 或状态。"""
    path, _, _ = _bundle(tmp_path / 'run')
    calls: Counter[Path] = Counter()
    original = RunArtifacts._hash

    def counted(run: RunArtifacts, candidate: Path) -> str:
        calls[candidate] += 1
        return original(run, candidate)

    monkeypatch.setattr(RunArtifacts, '_hash', counted)
    with RunArtifacts.open(path, verify_artifacts=True) as run:
        for _ in range(4):
            run.read_state('e1v1')
            run.predecessor('e1v1')
        assert calls and set(calls.values()) == {1}
        assert run.audit['artifact_verification'] == 'once'
        assert run.audit['artifacts']


def test_ordinary_same_size_update_invalidates_local_state(tmp_path: Path) -> None:
    """默认模式也不把普通文件更新后的内容混入此前解析缓存。"""
    path, _, _ = _bundle(tmp_path / 'run')
    with RunArtifacts.open(path) as run:
        assert bit_vector(run.read_state('setup').signals['Demo/%r']).unsigned == 0
        setup = path.parent / 'setup.kore'
        replacement = _state_text(8, 0)
        assert len(replacement.encode()) == setup.stat().st_size
        setup.write_text(replacement)
        assert bit_vector(run.read_state('setup').signals['Demo/%r']).unsigned == 8


def test_opt_in_rechecks_changed_file_version(tmp_path: Path) -> None:
    """同尺寸普通更新触发显式内容复验，旧 verified 记忆不掩盖不匹配。"""
    path, _, _ = _bundle(tmp_path / 'run')
    with RunArtifacts.open(path, verify_artifacts=True) as run:
        run.read_state('setup')
        (path.parent / 'setup.kore').write_text(_state_text(8, 0))
        with pytest.raises(TraceError) as caught:
            run.read_state('setup')
        assert caught.value.code == StopCode.HASH_MISMATCH


def test_changed_predecessor_rechecks_previously_accepted_history(tmp_path: Path) -> None:
    """前驱文件更新使已有边失效；默认不复验文件摘要也必须重新检查算法一致性。"""
    path, _, _ = _bundle(tmp_path / 'run')
    with RunArtifacts.open(path) as run:
        run.predecessor('e0v1')
        (path.parent / 'setup.kore').write_text(_state_text(8, 0))
        with pytest.raises(TraceError) as caught:
            run.predecessor('e0v1')
        assert caught.value.code == StopCode.INCONSISTENT_EVIDENCE


def test_semantic_checks_are_memoized_per_unchanged_state_and_edge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """一次通过后的状态/前驱结构比较可复用，不取消首次检查。"""
    import kcirct.trace.artifacts as artifacts

    path, _, _ = _bundle(tmp_path / 'run')
    metadata, history = artifacts.metadata_differences, artifacts.history_matches
    calls: Counter[str] = Counter()

    def compare_metadata(*args):  # type: ignore[no-untyped-def]
        calls['metadata'] += 1
        return metadata(*args)

    def compare_history(*args):  # type: ignore[no-untyped-def]
        calls['history'] += 1
        return history(*args)

    monkeypatch.setattr(artifacts, 'metadata_differences', compare_metadata)
    monkeypatch.setattr(artifacts, 'history_matches', compare_history)
    with RunArtifacts.open(path) as run:
        run.predecessor('e1v1')
        first = calls.copy()
        assert first['metadata'] == 2 and first['history'] == 1
        run.predecessor('e1v1')
        assert calls == first


@pytest.mark.parametrize('max_cache_bytes', [1, 128 * 1024 * 1024])
def test_projection_cost_includes_static_bytes_and_obeys_retention_budget(tmp_path: Path, max_cache_bytes: int) -> None:
    """静态 JSON 与状态 JSON 统一计费；静态结构过大时不能隐藏在缓存上限外。"""
    original, _, _ = _bundle(tmp_path / 'original')
    path = export_projection(original, tmp_path / 'projection')
    with RunArtifacts.open(path, budget=Budget(max_cache_bytes=max_cache_bytes)) as run:
        run.read_state('setup')
        expected = run.manifest.artifacts['trace_projection_static'].size_bytes
        artifact_key = run.states['setup'].artifact
        assert artifact_key is not None
        expected += run.manifest.artifacts[artifact_key].size_bytes
        assert run.cost.read_bytes == expected
        assert run.cost.states_read == 1
        assert run.cache_bytes <= max_cache_bytes
        run.read_state('setup')
        assert run.cost.read_bytes == expected * (2 if max_cache_bytes == 1 else 1)
        assert run.reader.parse_calls == 0
